# SPDX-PackageName: mastodon-apps
# SPDX-PackageSupplier: Ryan Finnie <ryan@finnie.org>
# SPDX-PackageDownloadLocation: https://forge.colobox.com/rfinnie/mastodon-apps
# SPDX-FileComment: Random poster Mastodon bot
# SPDX-FileCopyrightText: © 2025 Ryan Finnie <ryan@finnie.org>
# SPDX-License-Identifier: MPL-2.0

import datetime
import mimetypes
import pathlib
import random
import re
import sys
import time
import zlib

from bs4 import BeautifulSoup
import dateutil.parser

from .mastodon import BaseMastodon


class RandomPoster(BaseMastodon):
    name = "randomposter"
    calling_file = __file__
    listen = True
    re_strip_users = re.compile(r"^(\@[a-zA-Z0-9\.@\-_]+ +)+")
    re_strip_dots = re.compile(r"^[\. ]+")

    def setup(self):
        if self.args.scheduled:
            self.listen = False

    def add_app_args(self, parser):
        parser.add_argument("--scheduled", action="store_true", help="Scheduled cron mode")
        parser.add_argument("--random", action="store_true", help="Truly random post")
        parser.add_argument("--dry-run", action="store_true", help="Do not post")
        parser.add_argument("--datetime-override", help="Date/time override")

    def get_seed(self):
        seed = self.config.get("seed", 0)
        if isinstance(seed, int):
            return seed
        elif isinstance(seed, bytes):
            return zlib.crc32(seed)
        else:
            return zlib.crc32(str(seed).encode("UTF-8"))

    def get_posts(self, get_generation):
        out = []
        for post in self.config["posts"]:
            generation = post.get("generation", 1)
            if generation > get_generation:
                continue
            out.append(post)
        return out

    def get_generation(self, step):
        generations = self.config.get("generations", [{"generation": 1, "step": 0}])
        for g in sorted(generations, key=lambda x: x["generation"], reverse=True):
            if g["step"] <= step:
                return g["generation"]
        return 1

    def get_rrule(self, dtstart=None):
        if dtstart is None:
            dtstart = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
        rrulestr = self.config.get("rrule", "RRULE:FREQ=DAILY")
        return dateutil.rrule.rrulestr(rrulestr, dtstart=dtstart)

    def get_step_post(self, dt):
        step = self.get_rrule().replace(until=dt).count() - 1
        generation = self.get_generation(step)
        posts = self.get_posts(generation)
        step_base = step - (step % len(posts))
        mode = self.config.get("mode", "shuffled")
        if mode == "series":
            seed = None
        else:
            base_seed = self.get_seed()
            # Seed remains the same throughout the run of the posts,
            # but changes for the next run
            seed = base_seed + step_base
            rand = random.Random()
            rand.seed(seed, version=2)
            rand.shuffle(posts)
        pos = step % len(posts)
        post = posts[pos]
        self.logger.debug(
            "{} is generation {}, {} base -> {} step; picked position {}/{} in mode {}{}".format(
                dt, generation, step_base, step, pos, len(posts), mode, (" with seed {}".format(seed) if mode == "shuffled" else "")
            )
        )
        return post

    def backoff_attachments(self, attachment_ids, timeout=300):
        begin = datetime.datetime.now()
        wait_secs = 1
        while attachment_ids:
            self.logger.debug("Waiting {}s for attachment processing".format(wait_secs))
            time.sleep(wait_secs)
            for attachment_id in attachment_ids.copy():
                res = self.api("{}/api/v1/media/{}".format(self.url_base, attachment_id), get_result=True)
                if res.status_code == 200:
                    self.logger.debug("Attachment {} has processed".format(attachment_id))
                    attachment_ids.remove(attachment_id)
                else:
                    self.logger.debug("Attachment {} has not yet processed (status code {})".format(attachment_id, res.status_code))
            if (datetime.datetime.now() - begin) >= datetime.timedelta(seconds=timeout):
                raise TimeoutError("Timed out waiting for attachment processing")
            wait_secs *= 1.75

    def run(self):
        if self.args.datetime_override:
            conf_now = dateutil.parser.parse(self.args.datetime_override)
            if conf_now.tzinfo:
                conf_now = conf_now.astimezone(datetime.timezone.utc)
            else:
                conf_now = conf_now.replace(tzinfo=datetime.timezone.utc)
        else:
            conf_now = datetime.datetime.now(tz=datetime.timezone.utc)
        self.logger.debug("Assuming now is {}".format(conf_now))
        rrule = self.get_rrule()
        pick_next = rrule.after(conf_now)
        pick_now = rrule.before(pick_next)
        if self.args.random:
            post = random.choice(self.config["posts"])
            next_post = None
        else:
            post = self.get_step_post(pick_now)
            next_post = self.get_step_post(pick_next)

        def get_desc(post):
            if post.get("boost"):
                desc = "Boost: {}".format(post["boost"])
            else:
                desc = "Post: {}".format(post.get("status"))
            return desc

        self.logger.info("Now ({}): {}".format(pick_now, get_desc(post)))
        if next_post:
            self.logger.info("Next ({}): {}".format(pick_next, get_desc(next_post)))

        if post.get("boost"):
            if "/" in post["boost"]:
                params = {
                    "q": post["boost"],
                    "type": "statuses",
                    "resolve": "true",
                    "limit": "1",
                }
                r = self.api(
                    "{}/api/v2/search".format(self.url_base),
                    params=params,
                )
                boost_id = r["statuses"][0]["id"]
                self.logger.debug("Resolved {} to {}".format(post["boost"], boost_id))
            else:
                boost_id = str(post["boost"])

        if self.args.dry_run:
            return

        if post.get("boost"):
            # "unreblog" is idempotent
            self.api(
                "{}/api/v1/statuses/{}/unreblog".format(self.url_base, boost_id),
                method="POST",
            )
            self.api(
                "{}/api/v1/statuses/{}/reblog".format(self.url_base, boost_id),
                method="POST",
            )
            return
        else:
            self.post_post(post)

    def post_post(self, post, in_reply_to_id=None, status_prefix=None, visibility=None):
        attachments = post.get("attachments", [])
        backoffs = []
        attachment_ids = []
        for attachment in attachments:
            f = pathlib.Path(self.config["image_dir"], attachment["filename"])
            fh = f.open(mode="rb")
            data = {}
            description = attachment.get("description")
            if description:
                data["description"] = description
            attachment_mime = mimetypes.guess_type(f.as_uri())[0]
            attachment_filename = "attachment.{}".format(mimetypes.guess_extension(attachment_mime))
            res = self.api(
                "{}/api/v2/media".format(self.url_base),
                data=data,
                files={
                    "file": (attachment_filename, fh, attachment_mime),
                },
                method="POST",
                get_result=True,
            )
            j = res.json()
            attachment_id = j["id"]
            attachment_ids.append(attachment_id)
            if res.status_code == 202:
                backoffs.append(attachment_id)

        if backoffs:
            self.logger.debug("Attachments are still processing; checking status occasionally")
            self.backoff_attachments(backoffs)

        if visibility is None:
            visibility = self.config.get("visibility", "public")
        data = [
            ("sensitive", ("true" if post.get("sensitive") else "false")),
            ("visibility", visibility),
        ]
        for attachment_id in attachment_ids:
            data.append(("media_ids[]", attachment_id))
        status = post.get("status", "")
        if status_prefix:
            status = status_prefix + " " + status
        status = status.strip()
        if status:
            data.append(("status", status))
        if in_reply_to_id:
            data.append(("in_reply_to_id", in_reply_to_id))
        self.api(
            "{}/api/v1/statuses".format(self.url_base),
            data=data,
            method="POST",
        )

    def process_mention(self, mention):
        soup = BeautifulSoup(mention["status"]["content"], features="lxml")
        post_text = soup.get_text().strip()
        post_text = self.re_strip_users.sub("", post_text).strip()
        post_text = self.re_strip_dots.sub("", post_text).strip()
        post_text = post_text.lower()
        prompts = self.config.get("mention_prompts", ["random", "please", "give me", "another"])
        if any(prompt in post_text for prompt in prompts):
            post = random.choice(self.config["posts"])
            self.post_post(
                post,
                in_reply_to_id=mention["status"]["id"],
                status_prefix="@{}".format(mention["status"]["account"]["acct"]),
                visibility="unlisted",
            )
        elif "thank you" in post_text or "thanks" in post_text:
            self.api(
                "{}/api/v1/statuses/{}/favourite".format(self.url_base, mention["status"]["id"]),
                method="POST",
            )


def main():
    return RandomPoster().main()


if __name__ == "__main__":
    sys.exit(main())

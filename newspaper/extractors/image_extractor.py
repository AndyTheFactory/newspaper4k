"""Extracts images from article HTML, including top image and meta image."""

import logging
import re
import urllib.parse
from copy import copy

import requests
from lxml.html import HtmlElement
from PIL import Image, ImageFile

import newspaper.extractors.defines as defines
import newspaper.parsers as parsers
from newspaper import urls
from newspaper.configuration import Configuration
from newspaper.network import is_public_url, session
from newspaper.urls import urljoin_if_valid

log = logging.getLogger(__name__)


class ImageExtractor:
    """Extractor class for images in articles. Getting top image,
    image list, favicon, etc.
    """

    def __init__(self, config: Configuration) -> None:
        """Initialize the ImageExtractor.

        Args:
            config (Configuration): Configuration object controlling extraction behavior.
        """
        self.config = config
        self.top_image: str | None = None
        self.meta_image: str | None = None
        self.images: list[str] = []
        self.favicon: str | None = None
        self._chunksize = 1024

    def parse(self, doc: HtmlElement, top_node: HtmlElement, article_url: str) -> None:
        """Main method to extract images from a document.

        Args:
            doc (HtmlElement): Root element of the full HTML document.
            top_node (HtmlElement): The top article body node.
            article_url (str): URL of the article, used to resolve relative URLs.
        """
        self.favicon = self._get_favicon(doc)

        self.meta_image = self._get_meta_image(doc)
        if self.meta_image:
            self.meta_image = urljoin_if_valid(article_url, self.meta_image)
        self.images = [
            urljoin_if_valid(article_url, u)
            for u in self._get_images(doc)  # Tried to use top_node, but images
            # were not found in some cases (times_001.html)
            if u and u.strip()
        ]
        self.top_image = self._get_top_image(doc, top_node, article_url)

    def _get_favicon(self, doc: HtmlElement) -> str:
        """Extract the favicon from a website http://en.wikipedia.org/wiki/Favicon
        <link rel="shortcut icon" type="image/png" href="favicon.png" />
        <link rel="icon" type="image/png" href="favicon.png" />
        """
        meta = parsers.get_tags(doc, tag="link", attribs={"rel": "icon"}, attribs_match="substring")
        if meta:
            favicon = parsers.get_attribute(meta[0], "href")
            return favicon or ""
        return ""

    def _get_meta_image(self, doc: HtmlElement) -> str:
        """Prefer og:image, then og:image:secure_url and og:image:url.

        Match the URL properties exactly so dimensions are never used as image URLs.
        """
        candidates: list[tuple[str, int]] = []
        for elem in defines.META_IMAGE_TAGS:
            if "|" in elem["value"]:
                items = parsers.get_tags_regex(doc, tag=elem["tag"], attribs={elem["attr"]: elem["value"]})
            else:
                items = parsers.get_tags(
                    doc,
                    tag=elem["tag"],
                    attribs={elem["attr"]: elem["value"]},
                    attribs_match="exact",
                )

            candidates.extend((el.get(elem["content"]), elem["score"]) for el in items)

        candidates = [c for c in candidates if c[0]]

        candidates.sort(key=lambda x: x[1], reverse=True)

        return candidates[0][0] if candidates else ""

    def _get_images(self, doc: HtmlElement) -> list[str]:
        def get_src(image):
            # account for src, data-src and other attributes
            srcs = [image.attrib.get(x) for x in image.attrib if "src" in x]
            srcs = [x for x in srcs if x and not x.startswith("data:")]

            srcs.sort(key=lambda x: 0 if x.lower().startswith("http") else 1)

            return srcs[0] if srcs else None

        images = [get_src(x) for x in parsers.get_tags(doc, tag="img")]
        images = [x for x in images if x]

        return images

    def _get_top_image(self, doc: HtmlElement, top_node: HtmlElement, article_url: str) -> str:
        def node_distance(node1, node2):
            path1 = node1.getroottree().getpath(node1).split("/")
            path2 = node2.getroottree().getpath(node2).split("/")
            for i, (step1, step2) in enumerate(zip(path1, path2, strict=False)):
                if step1 != step2:
                    return len(path1[i:]) + len(path2[i:])

            return abs(len(path1) - len(path2))

        # If fetch_images is False, return meta_image without downloading for validation
        if not self.config.fetch_images:
            return self.meta_image if self.meta_image else ""

        # If fetch_images is True, validate image sizes by downloading
        if self.meta_image:
            if self._check_image_size(self.meta_image, article_url):
                return self.meta_image

        img_cand = []
        for img in parsers.get_tags(doc, tag="img"):
            if not img.get("src"):
                continue
            if img.get("src").startswith("data:"):
                continue

            if top_node is not None:
                distance = node_distance(top_node, img)
                img_cand.append((img, distance))
            else:
                if self._check_image_size(img.get("src"), article_url):
                    return img.get("src")

        img_cand.sort(key=lambda x: x[1])

        for img in img_cand:
            if self._check_image_size(img[0].get("src"), article_url):
                return img[0].get("src")

        return ""

    def _check_image_size(self, url: str, referer: str | None) -> bool:
        img = self._fetch_image(
            url,
            referer,
        )
        if not img:
            return False

        width, height = img.size

        if self.config.top_image_settings["min_width"] > width:
            return False
        if self.config.top_image_settings["min_height"] > height:
            return False
        if self.config.top_image_settings["min_area"] > width * height:
            return False

        if (
            re.search(r"(logo|sprite)", url, re.IGNORECASE)
            and self.config.top_image_settings["min_area"] > width * height / 10
        ):
            return False

        return True

    def _fetch_image(self, url: str, referer: str | None) -> Image.Image | None:
        def clean_url(url):
            """Url quotes unicode data out of urls"""
            if not isinstance(url, str):
                return url

            url = url.encode("utf8")
            url = "".join([urllib.parse.quote(c) if ord(c) >= 127 else c for c in url.decode("utf-8")])
            return url

        requests_params = copy(self.config.requests_params)
        requests_params["headers"]["Referer"] = referer
        max_retries = self.config.top_image_settings["max_retries"]

        cur_try = 0
        url = clean_url(url)
        if not url or not url.startswith(("http://", "https://")):
            return None

        allow_private = self.config.allow_private_hosts
        requests_params.pop("allow_redirects", None)

        response = None
        while True:
            try:
                if not allow_private and not is_public_url(url):
                    log.warning("blocked non-public image url: %s", url)
                    return None
                response = session.get(
                    url,
                    stream=True,
                    allow_redirects=False,
                    **requests_params,
                )
                hops = 0
                while response.is_redirect and hops < 5:
                    target = urllib.parse.urljoin(url, response.headers.get("Location", ""))
                    response.raw.close()
                    if not allow_private and not is_public_url(target):
                        log.warning("blocked non-public image redirect: %s", target)
                        return None
                    url = target
                    hops += 1
                    response = session.get(
                        url,
                        stream=True,
                        allow_redirects=False,
                        **requests_params,
                    )
                if response.is_redirect:
                    return None

                content_type = response.headers.get("Content-Type")

                if not content_type or "image" not in content_type.lower():
                    return None

                p = ImageFile.Parser()
                new_data = response.raw.read(self._chunksize)
                while not p.image and new_data:
                    try:
                        p.feed(new_data)
                    except (OSError, ValueError) as e:
                        log.warning(
                            "error %s while fetching: %s refer: %s",
                            str(e),
                            url,
                            requests_params["headers"].get("Referer"),
                        )
                        return None
                    except Exception as e:
                        # For some favicon.ico images, the image is so small
                        # that our PIL feed() method fails a length test.
                        is_favicon = urls.url_to_filetype(url) == "ico"
                        if not is_favicon:
                            raise e
                        return None
                    new_data = response.raw.read(self._chunksize)
                return p.image
            except requests.exceptions.RequestException:
                cur_try += 1
                if cur_try >= max_retries:
                    log.warning(
                        "error while fetching: %s refer: %s",
                        url,
                        requests_params["headers"].get("Referer"),
                    )
                    return None
            finally:
                if response is not None:
                    response.raw.close()
                    if response.raw._connection:
                        response.raw._connection.close()

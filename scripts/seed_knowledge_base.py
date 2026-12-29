import argparse
import json
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html import unescape
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.config import settings

USER_AGENT = "KingsLandingKBSeeder/1.0 (local RAG knowledge base)"
DATA_DIR = PROJECT_ROOT / "data" / "knowledge_base"
MAX_FILE_BYTES = 300 * 1024


@dataclass(frozen=True)
class SeedDocument:
    key: str
    content: str

    @property
    def content_type(self) -> str:
        return "text/markdown" if self.key.endswith(".md") else "text/plain"


@dataclass(frozen=True)
class GitDocsSource:
    name: str
    repo: str
    branch: str
    license: str
    paths: tuple[str, ...]
    suffixes: tuple[str, ...]
    weight: int
    strip_markup: bool = False

    def collect(self, limit: int) -> list[SeedDocument]:
        checkout = DATA_DIR / "repos" / self.name
        self._sparse_clone(checkout)
        documents: list[SeedDocument] = []
        for base in self.paths:
            base_path = checkout / base
            root = base_path.parent
            candidates = [base_path] if base_path.is_file() else sorted(base_path.rglob("*"))
            for path in candidates:
                if len(documents) >= limit:
                    return documents
                if not path.is_file() or path.suffix not in self.suffixes or path.stat().st_size > MAX_FILE_BYTES:
                    continue
                relative = path.relative_to(checkout).as_posix()
                text = path.read_text(encoding="utf-8", errors="replace")
                if self.strip_markup:
                    text = SgmlText.convert(text)
                if len(text.strip()) < 200:
                    continue
                url = f"https://github.com/{self.repo}/blob/{self.branch}/{relative}"
                key = f"{self.name}/{path.relative_to(root).as_posix()}"
                if self.strip_markup:
                    key = key.rsplit(".", 1)[0] + ".txt"
                documents.append(SeedDocument(key=key, content=f"Source: {url}\nLicense: {self.license}\n\n{text}"))
        return documents

    def _sparse_clone(self, checkout: Path) -> None:
        if not (checkout / ".git").exists():
            checkout.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["git", "clone", "--depth", "1", "--filter=blob:none", "--sparse", "--branch", self.branch,
                 f"https://github.com/{self.repo}.git", str(checkout)],
                check=True,
            )
        patterns = [f"/{path}" if Path(path).suffix else f"/{path}/" for path in self.paths]
        subprocess.run(["git", "-C", str(checkout), "sparse-checkout", "set", "--no-cone", *patterns], check=True)


class SgmlText:
    TAG = re.compile(r"<[^>]+>")
    BLANK_LINES = re.compile(r"\n{3,}")

    @classmethod
    def convert(cls, markup: str) -> str:
        text = cls.TAG.sub("", markup)
        return cls.BLANK_LINES.sub("\n\n", unescape(text)).strip()


class PoliteHttp:
    MAX_ATTEMPTS = 4

    @classmethod
    def get(cls, client: httpx.Client, url: str, params: dict[str, str | int]) -> httpx.Response:
        for attempt in range(1, cls.MAX_ATTEMPTS + 1):
            response = client.get(url, params=params)
            if response.status_code not in (429, 503) or attempt == cls.MAX_ATTEMPTS:
                response.raise_for_status()
                return response
            retry_after = response.headers.get("retry-after", "")
            delay = int(retry_after) if retry_after.isdigit() else 5 * 2 ** (attempt - 1)
            print(f"  rate limited by {httpx.URL(url).host}, waiting {delay}s")
            time.sleep(delay)
        raise RuntimeError("unreachable")


@dataclass(frozen=True)
class WikipediaSource:
    name: str
    titles: tuple[str, ...]
    weight: int
    license: str = "CC BY-SA 4.0"

    def collect(self, limit: int) -> list[SeedDocument]:
        documents: list[SeedDocument] = []
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=30) as client:
            for title in self.titles[:limit]:
                try:
                    response = PoliteHttp.get(
                        client,
                        "https://en.wikipedia.org/w/api.php",
                        params={"action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1,
                                "titles": title, "format": "json", "formatversion": 2},
                    )
                    page = response.json()["query"]["pages"][0]
                except (httpx.HTTPError, KeyError, IndexError) as e:
                    print(f"  skip wikipedia '{title}': {e}")
                    continue
                if page.get("missing") or not page.get("extract"):
                    print(f"  skip wikipedia '{title}': not found")
                    continue
                url = f"https://en.wikipedia.org/wiki/{page['title'].replace(' ', '_')}"
                slug = re.sub(r"[^A-Za-z0-9]+", "_", page["title"]).strip("_")
                documents.append(SeedDocument(
                    key=f"{self.name}/{slug}.txt",
                    content=f"Source: {url}\nLicense: {self.license}\nTitle: {page['title']}\n\n{page['extract']}",
                ))
                time.sleep(1)
        return documents


@dataclass(frozen=True)
class ArxivSource:
    name: str
    query: str
    weight: int
    license: str = "arXiv metadata (CC0 1.0)"
    atom_ns: dict[str, str] = field(default_factory=lambda: {"a": "http://www.w3.org/2005/Atom"})

    def collect(self, limit: int) -> list[SeedDocument]:
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=60, follow_redirects=True) as client:
            response = PoliteHttp.get(
                client,
                "https://export.arxiv.org/api/query",
                params={"search_query": self.query, "sortBy": "submittedDate", "sortOrder": "descending",
                        "max_results": limit},
            )
        root = ET.fromstring(response.text)
        documents: list[SeedDocument] = []
        for entry in root.findall("a:entry", self.atom_ns):
            paper_url = entry.findtext("a:id", "", self.atom_ns).strip()
            paper_id = paper_url.rsplit("/abs/", 1)[-1]
            title = " ".join(entry.findtext("a:title", "", self.atom_ns).split())
            abstract = " ".join(entry.findtext("a:summary", "", self.atom_ns).split())
            published = entry.findtext("a:published", "", self.atom_ns)[:10]
            authors = ", ".join(a.findtext("a:name", "", self.atom_ns) for a in entry.findall("a:author", self.atom_ns))
            documents.append(SeedDocument(
                key=f"{self.name}/{paper_id.replace('/', '_')}.txt",
                content=(f"Source: {paper_url}\nLicense: {self.license}\nTitle: {title}\nAuthors: {authors}\n"
                         f"Published: {published}\n\nAbstract:\n{abstract}"),
            ))
        return documents


SOURCES = [
    GitDocsSource("fastapi", "fastapi/fastapi", "master", "MIT", ("docs/en/docs/tutorial",), (".md",), 14),
    GitDocsSource("python", "python/cpython", "main", "PSF-2.0", ("Doc/tutorial", "Doc/howto"), (".rst",), 12),
    GitDocsSource("django", "django/django", "main", "BSD-3-Clause", ("docs/intro", "docs/topics"), (".txt",), 12),
    GitDocsSource("react", "reactjs/react.dev", "main", "CC BY 4.0", ("src/content/learn",), (".md",), 10),
    GitDocsSource("postgresql", "postgres/postgres", "master", "PostgreSQL License",
                  ("doc/src/sgml/start.sgml", "doc/src/sgml/query.sgml", "doc/src/sgml/advanced.sgml",
                   "doc/src/sgml/ddl.sgml", "doc/src/sgml/dml.sgml", "doc/src/sgml/queries.sgml",
                   "doc/src/sgml/indices.sgml", "doc/src/sgml/mvcc.sgml", "doc/src/sgml/perform.sgml",
                   "doc/src/sgml/textsearch.sgml"),
                  (".sgml",), 8, strip_markup=True),
    GitDocsSource("docker", "docker/docs", "main", "Apache-2.0", ("content/manuals/compose", "content/manuals/engine"), (".md",), 8),
    GitDocsSource("kubernetes", "kubernetes/website", "main", "CC BY 4.0",
                  ("content/en/docs/concepts/overview", "content/en/docs/concepts/workloads"), (".md",), 8),
    GitDocsSource("mdn", "mdn/content", "main", "CC BY-SA 2.5", ("files/en-us/web/javascript/guide",), (".md",), 8),
    WikipediaSource("wikipedia", (
        "Large language model", "Retrieval-augmented generation", "Transformer (deep learning architecture)",
        "Vector database", "Word embedding", "PostgreSQL", "Redis", "Docker (software)", "Kubernetes",
        "REST", "OAuth", "Microservices", "Multitenancy", "Continuous integration", "M-Pesa", "Safaricom",
    ), 12),
    ArxivSource("arxiv", "cat:cs.CL AND (abs:retrieval OR abs:agent)", 8),
]


class Manifest:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.uploaded: dict[str, int] = json.loads(path.read_text()) if path.exists() else {}

    def __contains__(self, key: str) -> bool:
        return key in self.uploaded

    def record(self, key: str, chunks: int) -> None:
        self.uploaded[key] = chunks
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.uploaded, indent=2, sort_keys=True))


class KnowledgeBaseSeeder:
    def __init__(self, api_url: str, api_key: str, session_id: str) -> None:
        self.api_url = api_url.rstrip("/")
        self.session_id = session_id
        self.client = httpx.Client(headers={"x-api-key": api_key}, timeout=900)
        self.manifest = Manifest(DATA_DIR / f"uploaded_{session_id}.json")

    def collect(self, total: int, only: set[str]) -> list[SeedDocument]:
        sources = [s for s in SOURCES if not only or s.name in only]
        weight_sum = sum(s.weight for s in sources)
        documents: list[SeedDocument] = []
        for source in sources:
            quota = max(1, round(total * source.weight / weight_sum))
            pending_quota = quota + sum(1 for key in self.manifest.uploaded if key.startswith(f"{source.name}/"))
            print(f"[{source.name}] collecting up to {quota} new files")
            try:
                collected = [d for d in source.collect(pending_quota) if d.key not in self.manifest][:quota]
            except (httpx.HTTPError, subprocess.CalledProcessError, ET.ParseError, KeyError) as e:
                print(f"[{source.name}] failed: {e}")
                continue
            print(f"[{source.name}] {len(collected)} files ready")
            documents.extend(collected)
        return documents[:total]

    def upload(self, documents: list[SeedDocument]) -> None:
        started = time.monotonic()
        total_chunks = 0
        for index, document in enumerate(documents, start=1):
            try:
                response = self.client.post(
                    f"{self.api_url}/files/upload",
                    params={"session_id": self.session_id},
                    files={"file": (document.key, document.content.encode("utf-8"), document.content_type)},
                )
                response.raise_for_status()
            except httpx.HTTPError as e:
                detail = e.response.text[:200] if isinstance(e, httpx.HTTPStatusError) else str(e)
                print(f"[{index}/{len(documents)}] FAILED {document.key}: {detail}")
                continue
            chunks = response.json()["chunks_indexed"]
            total_chunks += chunks
            self.manifest.record(document.key, chunks)
            print(f"[{index}/{len(documents)}] {document.key}: {chunks} chunks ({time.monotonic() - started:.0f}s elapsed)")
        print(f"done: {total_chunks} chunks from {len(documents)} files in {time.monotonic() - started:.0f}s")


def main() -> None:
    parser = argparse.ArgumentParser(description="Download openly licensed docs and upload them to the KingsLanding knowledge base.")
    parser.add_argument("--limit", type=int, default=100, help="number of new files to upload")
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument("--session-id", default=settings.knowledge_base_session_id)
    parser.add_argument("--sources", default="", help="comma-separated source names, e.g. fastapi,django")
    parser.add_argument("--dry-run", action="store_true", help="download and list files without uploading")
    args = parser.parse_args()

    seeder = KnowledgeBaseSeeder(args.api_url, settings.api_key, args.session_id)
    documents = seeder.collect(args.limit, {s.strip() for s in args.sources.split(",") if s.strip()})
    if args.dry_run:
        for document in documents:
            print(f"{document.key}  ({len(document.content)} chars)")
        print(f"{len(documents)} files, {sum(len(d.content) for d in documents)} chars total")
        return
    seeder.upload(documents)


if __name__ == "__main__":
    main()

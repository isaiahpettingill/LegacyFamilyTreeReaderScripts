"""Extract evidence windows from the workspace's machine-readable documents."""
import hashlib
import re
import subprocess
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zipfile import ZipFile

from .review import dump
from .settings import document_paths, OUT, DOCUMENTS

TYPES = {".txt", ".doc", ".docx", ".odt", ".rtf", ".pdf"}
CUE = re.compile(r"\b(?:boarders?|boarded with|boarding (?:with|at|house)|lodgers?|lodged with|lodging with|roomers?|roommates?|housemates?|shared (?:a |the )?(?:household|home)|lived with|resid(?:ed|ing) with|stayed with|hosted by|(?:next.door )?neighbou?rs?|friends? of|family friend|business partner|hired (?:man|hand|girl)|employ(?:ed by|er|ee)|servants?|housekeepers?|domestic help|witness(?:es|ed)?|godparents?|sponsors?|informant|co.residen\w+|raised by|foster(?:ed| parents?)?|step(?:son|daughter|mother|father)|half[- ](?:brother|sister)|married to|parents? (?:of|were)|(?:son|daughter|brother|sister|cousin) of)\b", re.I)


def process(path):
    suffix = path.suffix.lower()
    try:
        data = path.read_bytes()
        if suffix == ".txt":
            value = data.decode("utf-8-sig", errors="replace")
        elif suffix in (".docx", ".odt"):
            with ZipFile(path) as doc:
                root = ET.fromstring(doc.read("word/document.xml" if suffix == ".docx" else "content.xml"))
                blocks = root.findall(".//{*}p")
                value = "\n".join("".join(n.itertext()) for n in blocks)
        elif suffix == ".doc":
            with TemporaryDirectory(prefix="legacy-doc-") as folder:
                target = Path(folder)
                subprocess.run(["libreoffice", f"-env:UserInstallation={(target / 'profile').as_uri()}",
                                "--headless", "--convert-to", "txt:Text", "--outdir", folder, str(path)],
                               capture_output=True, timeout=45, check=True)
                value = (target / (path.stem + ".txt")).read_text(errors="replace")
        else:
            command = (["pdftotext", "-layout", str(path), "-"] if suffix == ".pdf" else
                       ["pandoc", "-f", "rtf", "-t", "plain", str(path)])
            value = subprocess.run(command, capture_output=True, timeout=35, check=True).stdout.decode("utf-8", errors="replace")
        status = "text scanned" if len(value.strip()) >= 30 else "no usable text layer"
        return path, status, hashlib.sha256(data).hexdigest(), value
    except (OSError, ValueError, ET.ParseError, subprocess.SubprocessError) as exc:
        return path, f"extraction error: {type(exc).__name__}", "", ""


def main():
    paths = document_paths(TYPES)
    manifest, windows = [], []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for path, status, checksum, value in pool.map(process, paths):
            relative = str(path.relative_to(DOCUMENTS))
            pages = value.split("\f")
            manifest.append({"path": relative, "status": status, "sha256": checksum, "text_characters": len(value)})
            for page, text in enumerate(pages, 1):
                for cue in CUE.finditer(text):
                    start = max(0, cue.start() - 160)
                    end = min(len(text), cue.end() + 160)
                    windows.append({"source": relative, "locator": f"page {page}, text offset {cue.start()}" if len(pages) > 1 else f"text offset {cue.start()}",
                                    "cue": cue.group(), "text": text[start:end]})
    dump(OUT / "network" / "document-scan.json", {"files": manifest, "evidence_windows": windows})
    print(len(manifest), "documents;", len(windows), "evidence windows", flush=True)


if __name__ == "__main__":
    main()

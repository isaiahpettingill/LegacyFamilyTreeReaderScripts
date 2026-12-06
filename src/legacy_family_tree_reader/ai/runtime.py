"""Pin local models and manage a localhost llama.cpp decision server."""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener, urlopen

LLAMA_REVISION = "184862801a8747ca9fc0a84501419581aa9d37aa"
DEFAULT_MODEL = "LiquidAI/d1-omni-600M-Q8_0"
GLINER_REPO = "onnx-community/gliner_small-v2.1"
GLINER_REVISION = "8142fb00740ccea973e64b1272949ff48653df5e"


@dataclass(frozen=True)
class Weight:
    repository: str
    revision: str
    filename: str
    sha256: str

    @property
    def url(self):
        return f"https://huggingface.co/{self.repository}/resolve/{self.revision}/{self.filename}"


MODELS = {
    DEFAULT_MODEL: Weight(
        "LiquidAI/d1-omni-600M-GGUF", "8eb2d2a1c5404bba8a34a88bd8e159c242197d51",
        "d1-omni-600M-Q8_0.gguf", "cd94463f4cac9c700ec6750df8df005bb6846de410e159d1f5e985e1171693d3",
    ),
    "LiquidAI/d1-2B-Q4_K_M": Weight(
        "LiquidAI/d1-2B-GGUF", "4a181094d1b6addfaa3a0956f78e7ab2aa406a0c",
        "d1-2B-Q4_K_M.gguf", "adca5789ad30ae6027e8e936749bb9f19673097492ab26fa1c5b69643ca50b4b",
    ),
}
GLINER = {
    "model.onnx": Weight(GLINER_REPO, GLINER_REVISION, "onnx/model_quantized.onnx",
                         "c76c90920547fd937aaf505e7f2de5ec73168bf1c25abbb55a298104cb061400"),
    "tokenizer.json": Weight(GLINER_REPO, GLINER_REVISION, "tokenizer.json",
                             "677203884d026e721115cf0daccf70ec4239545a13d6619e3e66d7151e0c9ce3"),
    "model-fp16.onnx": Weight(GLINER_REPO, GLINER_REVISION, "onnx/model_fp16.onnx",
                              "421c4a88b5894fab9c2b9f720ae0206e6acdaf335b9d660b95a4a4960a653348"),
}
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


LOCAL = build_opener(ProxyHandler({}), NoRedirect())


def ensure_weight(weight, target):
    def checksum(path):
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    if target.exists():
        if checksum(target) != weight.sha256:
            raise ValueError(f"{target} does not match the pinned SHA-256. Select a different cache directory.")
        return target
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    print(f"Downloading pinned model artifact {weight.repository}/{weight.filename}", flush=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        for attempt in range(3):
            try:
                with urlopen(weight.url, timeout=90) as response, temporary.open("wb") as dest:
                    shutil.copyfileobj(response, dest, length=1024 * 1024)
                break
            except (OSError, URLError):
                if attempt == 2:
                    raise
        if checksum(temporary) != weight.sha256:
            raise ValueError(f"Downloaded model file failed SHA-256 verification: {weight.filename}")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def ensure_gliner(directory):
    include_gpu = "gpu" in os.environ.get("LEGACY_AI_NER_DEVICES", "").split(",")
    for name, weight in GLINER.items():
        if name != "model-fp16.onnx" or include_gpu:
            ensure_weight(weight, directory / name)


def build_candidates():
    if shutil.which("nvcc"):
        yield "CUDA"
    if platform.system() == "Darwin" and shutil.which("xcrun"):
        yield "METAL"
    if shutil.which("glslc"):
        yield "VULKAN"
    yield "CPU"


def build_server(cache):
    build_root = cache / ("llama.cpp-" + LLAMA_REVISION)
    suffix = ".exe" if os.name == "nt" else ""
    for backend in build_candidates():
        build = build_root / backend.lower()
        locations = [build / "bin" / ("llama-server" + suffix),
                     build / "bin" / "Release" / ("llama-server" + suffix)]
        for location in locations:
            if location.is_file():
                return location
        if not shutil.which("git") or not shutil.which("cmake"):
            raise RuntimeError("Install git, CMake and a C/C++ toolchain, or supply a system llama-server.")
        build_root.mkdir(parents=True, exist_ok=True)
        source = build_root / "source"
        if not (source / ".git").exists():
            source.mkdir(exist_ok=True)
            subprocess.run(["git", "init", str(source)], check=True)
        existing = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                                  capture_output=True, text=True).stdout.strip()
        if existing != LLAMA_REVISION:
            subprocess.run(["git", "-C", str(source), "fetch", "--depth", "1",
                            "https://github.com/ggml-org/llama.cpp.git", LLAMA_REVISION], check=True)
            subprocess.run(["git", "-C", str(source), "checkout", "--detach", LLAMA_REVISION],
                           check=True)
        flags = [f"-DGGML_{name}={'ON' if backend == name else 'OFF'}"
                 for name in ("CUDA", "METAL", "VULKAN")]
        print(f"Building pinned llama.cpp with {backend}", flush=True)
        try:
            subprocess.run(["cmake", "-S", str(source), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
                            "-DLLAMA_CURL=OFF", *flags], check=True)
            subprocess.run(["cmake", "--build", str(build), "--config", "Release", "--target",
                            "llama-server", "--parallel", str(min(8, os.cpu_count() or 2))], check=True)
            for location in locations:
                if location.is_file():
                    return location
        except subprocess.CalledProcessError:
            if backend == "CPU":
                raise
    raise RuntimeError("Could not build llama-server")


def devices(executable):
    result = subprocess.run([str(executable), "--list-devices"], capture_output=True, text=True, timeout=30)
    all_devices = result.stdout + result.stderr
    for backend in ("CUDA", "(?:Metal|MTL)", "Vulkan"):
        matches = re.findall(rf"(?im)^\s*({backend}\d*)\s*:", all_devices)
        yield from dict.fromkeys(matches)
    yield "none"


def model_info(endpoint):
    try:
        with LOCAL.open(endpoint + "/v1/models", timeout=3) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"Local endpoint {endpoint} returned HTTP {exc.code}") from exc
    except (OSError, URLError):
        return None


class LocalDecisionServers:
    def __init__(self, args, output):
        self.args = args
        self.output = output
        self.children = {}
        self.checked = set()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for endpoint in list(self.children):
            self.stop(endpoint)

    def stop(self, endpoint):
        _, process = self.children.pop(endpoint)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        self.checked = {pair for pair in self.checked if pair[0] != endpoint}

    def server_options(self):
        system = self.args.llama_server or shutil.which("llama-server") or shutil.which("llama-server.exe")
        if system:
            yield system
        if not self.args.llama_server and not self.args.no_llama_install:
            yield build_server(self.args.runtime_cache)
        elif not system:
            raise RuntimeError("No system llama-server was found and automatic installation is disabled.")

    def ensure(self, endpoint, alias):
        if (endpoint, alias) in self.checked:
            return
        if endpoint in self.children:
            self.stop(endpoint)
        info = model_info(endpoint)
        if info is not None:
            available = {m["id"] for m in info["data"]}
            if alias not in available:
                raise RuntimeError(f"{endpoint} serves {', '.join(sorted(available))}; expected {alias}")
            print(f"Using existing llama.cpp endpoint {endpoint} for {alias}", flush=True)
            self.checked.add((endpoint, alias))
            return
        weights = ensure_weight(MODELS[alias], self.args.runtime_cache / "models" / MODELS[alias].filename)
        address = urlsplit(endpoint)
        log = self.output / f"llama-server-{address.port or 80}.log"
        with log.open("a") as output:
            for binary in self.server_options():
                try:
                    available_devices = list(devices(binary))
                except (OSError, subprocess.TimeoutExpired) as exc:
                    print(f"{binary} could not list devices: {exc}", flush=True)
                    continue
                for device in available_devices:
                    print(f"Starting llama.cpp on {device} for {alias}", flush=True)
                    server = subprocess.Popen([
                        str(binary), "--model", str(weights), "--alias", alias, "--device", device,
                        "--n-gpu-layers", "0" if device == "none" else "99",
                        "--host", address.hostname, "--port", str(address.port or 80),
                        "-c", "8192", "-b", "4096", "-ub", "4096", "-np", "4", "--no-webui",
                    ], stdout=output, stderr=output)
                    self.children[endpoint] = (alias, server)
                    deadline = time.monotonic() + 120
                    while server.poll() is None and time.monotonic() < deadline:
                        try:
                            live = model_info(endpoint)
                        except RuntimeError:
                            live = None
                        if live is not None and any(m["id"] == alias for m in live["data"]):
                            self.checked.add((endpoint, alias))
                            return
                        time.sleep(.5)
                    self.stop(endpoint)
        raise RuntimeError(f"llama-server could not load {alias}. See {log}.")

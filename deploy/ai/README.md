# Local Legacy AI pipeline

This is a separate command alongside the Legacy Family Tree converter. It takes one Legacy 9 FDB/MDB, a raw SQLite dump the converter supports, or a single-dataset SQLite export from the converter. Keep each source in its own run folder. Legacy IDs can collide across datasets.

The stages are import, duplicate review, household and relationship review, GLiNER extraction, searchable tree construction, and note-subject review. They retain separate source records, model decisions, review CSVs, private labels, and a restricted public FamilySearch review. The output is private local research data. The package contains code and documentation. Provide your own dataset, documents and model weights at run time.

## Run natively

From the repo, install with `uv sync --extra ai --extra warehouse`. FDB/MDB input needs `mdb-tables` and `mdb-export` from mdbtools on PATH. An existing normalized SQLite input needs neither.

The default decision model is [Liquid AI d1-omni-600M Q8_0](https://huggingface.co/LiquidAI/d1-omni-600M-GGUF/tree/8eb2d2a1c5404bba8a34a88bd8e159c242197d51), used with text prompts. The optional regular [d1-2B Q4_K_M](https://huggingface.co/LiquidAI/d1-2B-GGUF/tree/4a181094d1b6addfaa3a0956f78e7ab2aa406a0c) is available as `--model LiquidAI/d1-2B-Q4_K_M`, or only for note attribution via `--subject-model`.

The launcher reuses an existing localhost endpoint with the requested alias first. Otherwise it uses `llama-server` on PATH or the executable supplied via `--llama-server`. If no executable is available, it builds one pinned llama.cpp revision in the local cache. It tries CUDA when the CUDA toolkit is available, Metal on macOS, Vulkan when the Vulkan shader tools are available, and CPU as fallback. Source builds need git, CMake and a C/C++ toolchain. Use `--no-llama-install` to disable automatic compilation. Servers started by the launcher shut down when the run ends.

The launcher downloads decision GGUFs and [GLiNER small v2.1 ONNX](https://huggingface.co/onnx-community/gliner_small-v2.1/tree/8142fb00740ccea973e64b1272949ff48653df5e) from pinned Hugging Face revisions and verifies SHA-256 checksums. For a prestarted server, the launcher checks its model alias. The operator controls the actual weights served by that process. GLiNER defaults to the CPU quantized model and pinned tokenizer, and its chunk cache lets extraction resume. Use `--gliner` for a directory of existing pinned GLiNER files and `--runtime-cache` to relocate the llama.cpp build and GGUF cache. PDF, RTF and binary Word extraction uses `pdftotext`, Pandoc and LibreOffice when available. Scan-only or unextractable files are listed in the run manifest for documents.

```sh
uv run --extra ai legacy-family-tree-ai run /path/to/family.fdb /private/run \
  --documents /private/documents --anchor 42
```

Use `--anchor` more than once to provide several starting people. With no anchors, the whole imported dataset is in scope. Use `--through import` to convert only or `--through entities` to stop after GLiNER extraction. Run the same command again to resume. `--as-of YYYY-MM-DD` fixes the privacy and obituary-hint date. A private, explicitly supplied `--curated-relationships` JSON file can carry earlier human-reviewed findings forward.

The main output is `genealogy/transformed-tree.sqlite`. AI links are proposals with source evidence. The tool creates no FamilySearch changes.

## Podman or Docker

The container includes mdbtools and the document converters, so Access drivers are unnecessary. From the repo root, build with Podman on Linux.

```sh
podman build -t legacy-family-ai -f deploy/ai/Containerfile \
  --ignorefile deploy/ai/Containerfile.dockerignore .
```

For Docker, use `docker build -t legacy-family-ai -f deploy/ai/Containerfile .`. Its Dockerfile-specific ignore file limits the build context to source files. For host GPU access, run llama.cpp on the host and use Linux host networking to reach its loopback endpoint. The image can also build a CPU server in its runtime cache when no endpoint or executable is available.

```sh
podman run --rm --network host --userns=keep-id \
  -v /private/input:/input:ro -v /private/output:/output \
  legacy-family-ai run /input/family.fdb /output/run \
  --runtime-cache /output/cache --gliner /output/cache/gliner
```

For Docker on Linux, use `docker run` with `--user "$(id -u):$(id -g)"` in place of the Podman user namespace flag. Container and host run paths are part of the recorded recipe. Resume from the same mounts.

## Optional DuckDB warehouse

Use SQLite for the importer, review records and full-text search. Materialize a DuckDB file when you want local analytical joins, summaries or Parquet exports. The warehouse is a private snapshot of selected tables and review views, so rebuild it at a new path after a review run changes.

```sh
uv run --extra warehouse legacy-family-tree-ai warehouse \
  /private/run/genealogy/transformed-tree.sqlite /private/run/family.duckdb
```

Share the source package or image by itself. Run folders, SQLite databases, DuckDB snapshots, notes, reports and model files remain separate.

# Contributing

OpenSpline accepts bug reports, fixes, and documentation changes. The core tests run without an NVIDIA GPU.

## Prerequisites

- Python 3.10, 3.11, or 3.12
- [uv](https://docs.astral.sh/uv/)
- Node.js 20 or newer. CI uses Node.js 22.
- npm
- ffmpeg, which CI installs before `uv run pytest`

The GPU service is separate. The commands below use the CPU-only test backend.

## Install and build

From the repository root:

```bash
uv sync --all-packages
npm ci
npm run build
```

`uv sync --all-packages` installs the Python workspace. `npm ci` installs the Node, browser, and React workspaces. `npm run build` builds those packages and copies the browser assets.

## Run the tests

```bash
uv run pytest
npm test
npm run check
```

- `uv run pytest` runs the Python tests in `tests/`.
- `npm test` runs the Node tests in `tests/*.test.mjs`.
- `npm run check` runs `tsc --noEmit` in each workspace that defines a `check` script.

These are the same core commands CI runs after the install and build steps. CI also checks `install.sh` and `run.sh` with `sh -n`, runs the optional demo provider test, validates the NVIDIA dependency locks, and builds the Python packages. Those extra jobs are not required for a first change to the SDKs or docs.

## CPU-only test backend

Start a static-portrait development service without a GPU:

```bash
uv run openspline serve --backend test --dev
```

The service listens on `http://127.0.0.1:7860` by default. Pass `--host` or `--port` to change that. Open `http://localhost:7860` after it starts.

## Find an issue and open a pull request

1. Look through the [open issues](https://github.com/openspline/openspline/issues). Documentation tasks are labeled `documentation`.
2. Fork the repository and create a branch from `main`.
3. Make the change and run the tests above.
4. Open a pull request against `main`.
5. In the pull request, say which commands you ran and whether they passed. Include the Python and Node.js versions you used.

Keep the pull request focused on one change. If the change affects setup or validation, update this guide and [the development reference](docs/reference/development.mdx) together.

## More detail

- [Develop and validate](docs/reference/development.mdx)
- [README development notes](README.md)

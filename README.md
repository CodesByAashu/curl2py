# cURL2Py

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)

Convert cURL commands into Python HTTP client code and inspect the request before using the generated script.

cURL2Py parses a cURL command locally. It does not execute the cURL command or send the request during conversion.

## Contents

- [What it does](#what-it-does)
- [Requirements](#requirements)
- [Installation](#installation)
- [Quick interactive mode](#quick-interactive-mode)
- [Command-line usage](#command-line-usage)
- [Supported backends](#supported-backends)
- [Project files](#project-files)
- [Security notes](#security-notes)
- [Limitations](#limitations)
- [License](#license)

## What it does

- Converts cURL commands into Python code.
- Produces a request analysis covering the method, URL, headers, cookies, authentication, body, redirects, timeouts, TLS, proxy settings and other request behaviour.
- Reports unsupported options and conversion diagnostics.
- Supports multiple Python HTTP client backends.
- Accepts commands from interactive input, a text file, standard input or a command-line argument.
- Supports POSIX-style and Windows CMD command quoting modes.

## Requirements

- Python 3.10 or newer.
- pip.
- The packages listed in `requirements.txt` for the included HTTP client backends.

The converter's parser and analysis engine use the Python standard library. The packages in `requirements.txt` provide the generated code's `requests`, `httpx` and `aiohttp` backends. The `urllib` backend is part of Python's standard library.

## Installation

### Linux, macOS or Windows

Download and extract the repository ZIP, or clone the repository:

```bash
git clone YOUR_REPOSITORY_URL
cd curl2py
python -m venv .venv
```

Activate the virtual environment.

Linux or macOS:

```bash
source .venv/bin/activate
```

Windows PowerShell:

```powershell
.venv\Scripts\Activate.ps1
```

Install dependencies:

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If you downloaded the ZIP from GitHub, extract it and open a terminal in the extracted project folder before running the commands above.

## Quick interactive mode

Run:

```bash
python quickstart.py
```

Paste a cURL command when prompted. Multi-line commands using trailing backslashes are supported.

For each command, quick mode:

1. Parses the cURL command using the original converter.
2. Prints the request analysis.
3. Prints the generated Python code.
4. Saves the generated code to `converted.py` in the current directory.
5. Waits for another cURL command.

Press `Ctrl-D` on Linux or macOS to exit. On Windows, use `Ctrl-Z` followed by Enter.

**Output behaviour:** `converted.py` is replaced each time a new command is converted. Move or rename the file if you want to keep an earlier result.

### Example input

```bash
curl 'https://jsonplaceholder.typicode.com/posts/1' \
  -H 'Accept: application/json'
```

The analysis and generated Python are printed in the terminal. The generated script is saved as `converted.py`.

## Command-line usage

The original converter remains available as `curl2py.py` and retains its command-line interface.

Show help:

```bash
python curl2py.py --help
```

Show version:

```bash
python curl2py.py --version
```

Convert a command supplied directly:

```bash
python curl2py.py -c "curl 'https://jsonplaceholder.typicode.com/posts/1' -H 'Accept: application/json'"
```

Read a cURL command from a file:

```bash
python curl2py.py -i request.txt -o converted.py
```

Print the request analysis:

```bash
python curl2py.py -i request.txt --analyze
```

Choose a backend:

```bash
python curl2py.py -i request.txt --backend requests
python curl2py.py -i request.txt --backend httpx
python curl2py.py -i request.txt --backend aiohttp
python curl2py.py -i request.txt --backend urllib
```

List backend details and known limitations:

```bash
python curl2py.py --list-backends
```

Read from standard input:

```bash
cat request.txt | python curl2py.py --stdin
```

## Supported backends

| Backend | Generated client | Dependency |
|---|---|---|
| `requests` | Synchronous | `requests` |
| `httpx` | Synchronous | `httpx` |
| `aiohttp` | Asynchronous | `aiohttp` |
| `urllib` | Synchronous | Python standard library |

The original converter uses `requests` by default. Backend-specific limitations are reported by `--list-backends` and in conversion diagnostics. A supported backend does not mean every cURL feature has an exact equivalent in that client.

## Project files

| File | Purpose |
|---|---|
| `curl2py.py` | Original cURL parser, request analysis and Python code generator. Preserved unchanged in this package. |
| `quickstart.py` | Small interactive front end that prints analysis and generated code and saves `converted.py`. |
| `requirements.txt` | Python packages for the included `requests`, `httpx` and `aiohttp` backends. |
| `README.md` | Installation, usage, backend and project documentation. |
| `LICENSE` | Apache License 2.0. |
| `.gitignore` | Excludes Python cache, virtual environments and generated output. |

## Security notes

- Conversion is local. The converter parses the supplied text; it does not run the cURL command or make its HTTP request.
- Generated Python code can contain cookies, bearer tokens, authorization headers, passwords or other credentials copied from the cURL command.
- Review generated code before running it. Running the generated script can make a real network request and may send those credentials to the URL in the command.
- Do not commit real session cookies, API keys, access tokens or private request data to a public repository.
- Shell expressions and environment-variable references may require values to be present in the environment when the generated script runs. Read the analysis and diagnostics before relying on the output.

## Limitations

cURL and Python HTTP clients do not have identical behaviour. Some cURL flags are unsupported, partially supported or represented differently by a selected backend. The converter reports diagnostics for known differences, but the generated code should still be reviewed and tested for the request you need.

The converter does not execute shell substitutions, expand arbitrary shell programs or fetch data during conversion. Referenced local files must exist when the generated Python code is run if the generated code needs to read them.

## License

This project is distributed under the Apache License 2.0. See [LICENSE](LICENSE).

Copyright 2026 Aayush Maurya.

# Third-Party Notices and Upstream Attribution

`gemini-subagent` builds directly upon architectural designs, protocol abstractions, and MIT-licensed components from the following two upstream open-source projects. Both original MIT license texts and copyright notices are preserved verbatim below.

---

## 1. agx (`xsser/agx`)

- **Repository**: https://github.com/xsser/agx
- **License**: MIT License
- **Upstream Contributions Preserved**: Gemini Web Agent protocol bridge, CLI / MCP Server / Vertex-compatible gateway interface semantics, and Cloud session schema.
- **Enhancements in `gemini-subagent`**: Persistent HTTP/2 connection pooling, in-process async worker pool, `1061` Ego / Chrome CDP session self-healing, and `model_actual` response fidelity telemetry.

### Verbatim Upstream License (`xsser/agx`)

```text
MIT License

Copyright (c) 2026 Contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 2. geminidock (`hejingzhouai/geminidock`)

- **Repository**: https://github.com/hejingzhouai/geminidock
- **License**: MIT License
- **Upstream Contributions Preserved**: macOS `Gemini.app` background zero-popup task dispatch workflow, Accessibility (AX) interaction model, and MCP subagent contract.
- **Enhancements in `gemini-subagent`**: Resident Swift Unix Domain Socket (UDS) AX Daemon, kernel-level `kqueue` event wakeup replacing busy polling, 4+4 concurrency mutex locks, and Seatbelt `.venv` environment self-healing.

### Verbatim Upstream License (`hejingzhouai/geminidock`)

```text
MIT License

Copyright (c) 2026 GeminiDock contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 3. Release Compliance Checklist

- Confirm both verbatim upstream MIT license files remain bundled unmodified in source and release archives.
- Confirm no proprietary binaries, session cookies, credentials, or private local paths are tracked in version control.

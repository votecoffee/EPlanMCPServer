# EPLAN Windows relay

The optional Windows relay serves a pinned SDK discovery catalog and starts the
existing stable Python entry when a request needs the live server. Its byte-range
lease shares the application's 19 metadata slots. A relay admission leaves one
slot available for backend activation, and each admitted actor has the existing
128 MiB kernel limit.

Build against a reviewed immutable installation and the exact discovery profiles
captured from its SDK. The output directory must be new and separate from the
backend installation.

```powershell
python scripts/build_relay.py <installation> <profile.json> <output> --idle-xml
```

With `--idle-xml`, only the standalone local-reader profile can retire a backend.
A connection must start from cached initialization and use only `eplan_read_xml`
before retirement. After 30 seconds without activity, the relay pauses new
dispatch and sends a private fence. The backend must confirm that SDK requests
and output have drained, the original worker tree demoted cleanly, and no claims
remain unresolved. A natural backend exit returns its slot. The original chat
pipe remains open, and a later request uses a fresh backend with the saved
observations. Other traffic keeps the original backend resident.

The relay's framing and discovery code incorporates the Windows pattern from
GMMCPServer by votecoffee under the repository's MIT license. Generated selectors,
runtime inventories, profiles, executables, and validation fixtures remain
outside the public source tree.

# Input_data/

Place your running-config text files here. The converter accepts any readable
file under the directory you pass to `--input` (one device per file, multiple
devices per file, or a mix — see `DESIGN.md` section 4.1.1).

## Bundled reference sample

| Subdirectory | Description |
|---|---|
| [`sample1/`](sample1/README.md) | Reference lab: the original running-configs, mixed CDP/LLDP show text, and one VXLAN EVPN leaf pair |

Quick start:

```bash
python -m config_converter.src.convert \
    -i config_converter/Input_data/sample1/ \
    -o config_converter/Output_data/ns_commands.txt
```

Add your own sample folders as siblings of `sample1/` (e.g. `Input_data/my_site/`)
or point `--input` at any directory outside this tree.

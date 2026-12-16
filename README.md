# archivist

Read-only discovery scanner and report for a NAS (Phase 1 of `Personal_Digital_Archivist.md`).

```
uv sync
uv run archivist scan /mnt/nas --catalog nas.db          # walk + hash
uv run archivist report --catalog nas.db -o report.md
```

Try a small, surgical run first:

```
uv run archivist scan /mnt/nas/Backup2017/Clients --root /mnt/nas --catalog sample.db --dry-run
uv run archivist scan /mnt/nas --catalog sample.db --sample 5% --hash-max-size 100MB
uv run archivist scan /mnt/nas --catalog sample.db --max-files 5000 --exclude '@Recycle*' --exclude '*.tmp'
```

See `archivist scan --help` for all scoping options. The scanner never writes under the scan root.

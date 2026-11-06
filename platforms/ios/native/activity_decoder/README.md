# Activity probe VM (Windows host, offline)

Only the Activity bytecode hot path is native. USB/RSD/DVT, confirmed storage,
SDK configuration, frame-field meaning, windows and reports remain Python.
This DLL neither connects a device nor injects code into an iPhone.

Build from the iOS project directory:

```powershell
.venv-ios/Scripts/python.exe -B native/activity_decoder/build.py --toolchain "<LLVM bin directory>"
.venv-ios/Scripts/python.exe -B native/activity_decoder/build.py --toolchain "<LLVM bin directory>" --ubsan-trap --output native/activity_decoder/build-ubsan
```

Use the already installed NDK Windows clang/lld; no Windows CRT import library is
required. The build invokes x86_64-pc-windows-msvc, freestanding C11, no builtins,
no stack protector, then COFF link /dll /noentry /nodefaultlib /noimplib.
The compiler and linker emit binary stdout, captured as bytes by Python. This
avoids the observed direct file-open denial on this host. PE timestamps are 0.
The source provides its own memcpy/memset for compiler-generated aggregate copies.
The build does not install anything. This host needs the compiler process outside
the restricted execution sandbox; that is a tool-execution boundary, not a
requirement to disable decoder memory checks.

`activity_decoder.h` is the ABI. A host supplies native `malloc(size_t)` and
`free(void*)` addresses with lifetime at least that of the VM (Python adapter uses
ucrtbase). These are direct C calls, not Python allocator callbacks. All owned
allocations, their size headers and the VM itself are included in requested-live
bytes. CRT allocator metadata/rounding and Python objects are not counted there;
process peak working set is measured separately.

Ownership:

- The VM is single-owner/single-threaded; do not concurrently call feed/reset/
  destroy/cancel. Cancel is supported between feeds or in a synchronous row
  callback. Async cross-thread cancellation is not promised by this ABI.
- Feed borrows one DATA pointer for that call. Pending opcode bytes are copied
  into a geometrically grown owned carry buffer, bounded by confirmed source size.
  An incomplete push retains its already-scanned word count. It does not re-scan
  all old words at each DATA split, nor build a Python arbitrary-precision integer.
- Values are immutable bytes/tuples/sentinel. Copy increments a reference; struct
  moves existing stack references into a new immutable tuple. Acyclicity follows
  from only referring to previously existing objects. Depth, live nodes, edges,
  stack and requested allocation limits independently reject excessive DAGs.
- Row callback values and table name/column pointers are borrowed until the
  callback returns. The adapter materializes only target FrameStats, their args,
  and CAMetalLayerMetadata rows; other rows still execute all VM operations in C.
  Diagnostic selection=2 observes rows containing >8192 byte leaves; that historic
  comparison threshold is not a parser limit. selection=0 is for protocol tests.
- SDK Python struct objects are lists, so the adapter maps native tuples to lists
  to preserve exact native serialization. Full bytes, including zero padding and
  9-byte IDs, are preserved. SDK scalar format decoding remains Python.
- Table reset clears stack, as the pinned SDK does; the table vector remains.
  Explicit ad_reset clears the whole VM, ownership graph, failure and metrics.
  ad_destroy frees everything. After any failure, inspect prefix/metrics then
  reset or destroy; do not resume the failed VM as if the bytecode were skipped.

Push uses a linear two-pass 14-bit word scan/byte packing and exactly matches the
pinned SDK's additional padding byte when bit count is divisible by 8. Unknown
opcodes, malformed continuations, invalid indices, underflow and bad debug
references fail explicitly. Deliberately malformed streams that Python happened
to accept through negative indexing or permissive slicing are rejected.

Diagnostics contain layer/error number, actual/limit, current DATA seq, opcode
offset in the decoder's combined carry buffer, counters and allocation peaks.
That offset is not a field byte range inside the current DATA. The Python adapter
retains all fully decoded selected rows/windows on later errors, with incomplete
argument joins and coverage explicitly marked. No matching target is insufficient
frame coverage, even when VM decoding completed. Nothing here certifies App FPS.

The unified offline capacity profile and real/stress evidence are documented in
docs-local/ios-native-activity-20261103/delivery.md.

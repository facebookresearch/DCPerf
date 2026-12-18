# TaoBench clean install with Python 3.14

Use a disposable test host with the patched default Benchpress package. These
installers change system packages; do not run this check on a shared host.

1. Start with a fresh Benchpress workdir and no system Ninja installation. Put
   Python 3.14 first on `PATH` and verify `python3 --version`.
2. Run `./benchpress install tao_bench_autoscale`. In `install.log`, check that
   Folly's `getdeps.py` downloads and bootstraps Ninja **1.12.1**, not 1.10.2,
   and that it does so with Python 3.14. A run that uses system Ninja does not
   exercise this path.
3. Verify install succeeds and creates the TaoBench server and client binaries.
   Repeat with fresh scratch space on each supported architecture.

Last run (2026-12-18): Under Python 3.14.10, verified both installers' shell
syntax and that the patch is referenced before `getdeps.py`. Applying the
patch to a clean 1.10.2 manifest produced the same Linux pin as D76523565.
A full clean install was not run: the source archive fetch returned HTTP 403.

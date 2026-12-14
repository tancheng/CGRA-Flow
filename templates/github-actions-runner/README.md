# CGRA-Flow BYO GitHub Actions Runner (Free 16 GB RAM)

Run **CGRA-Flow Area/Power (`CACTI` + `Yosys slang` + `OpenSTA`)** and **OpenROAD Place & Route (`nangate45`)** directly on your own free GitHub Actions runner (**4 vCPU / 16 GB RAM native x86_64 Linux**) — zero local Docker setup, zero cloud server cost, and no shared queue.

## 1-Minute Setup

1. Create a **public** repository on GitHub (e.g. `my-cgra-flow-runner`) — or click **Use this template** if published as a GitHub Template Repository.
2. Copy `.github/workflows/cgra-flow-job.yml` into your repository.
3. In the **CGRA-Flow Web UI → 4. Layout → Run on Your Own GitHub Actions**, enter:
   - Your repository (`<username>/my-cgra-flow-runner`)
   - A fine-grained GitHub Personal Access Token (PAT) with **Actions: Read and write** scoped **only** to that repository.
4. Click **Dispatch Synthesis** or **Dispatch Layout**. Results (`result.json`, `final_*.webp`, `6_final.gds`) are uploaded as GitHub Actions artifacts.

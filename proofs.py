"""Check all Rocq fences in one article together, preserving their positions."""

import json
import subprocess
import tempfile
from pathlib import Path


def annotate(blocks):
    switch = Path(__file__).with_name(".opam-switch")
    prefix = ["opam", "exec", f"--switch={switch.read_text().strip()}", "--"] if switch.exists() else []

    with tempfile.TemporaryDirectory() as directory:
        # The language server can recover from errors. Require a successful batch
        # compilation too, including closed proofs and sections at end of file.
        Path(directory, "Article.v").write_text("\n".join(blocks), encoding="utf-8")
        subprocess.run(
            [*prefix, "rocq", "compile", "-q", "Article.v"],
            cwd=directory,
            stdout=subprocess.DEVNULL,
            check=True,
        )
        command = [*prefix, "alectryon", "--coq-driver", "coqlsp", "--frontend", "coq.json"]
        command += ["--stdin-filename", "Article.v.json", "--backend", "snippets-html"]
        result = subprocess.run(
            [*command, "--copy-assets", "none", "-o", "-", "-"],
            cwd=directory,
            input=json.dumps(blocks),
            text=True,
            capture_output=True,
        )
        if result.returncode:
            raise ValueError(result.stderr)
        snippets = result.stdout.split("<!-- alectryon-block-end -->")
        if len(snippets) != len(blocks) + 1 or snippets.pop().strip():
            raise ValueError("Alectryon did not return one snippet per Rocq fence")
        return snippets

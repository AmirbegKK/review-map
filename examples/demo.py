"""Open the example map against two commits in a temporary Git repository."""

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main() -> None:
    with TemporaryDirectory(prefix="review-map-demo-") as directory:
        repo = Path(directory)

        def git(*args: str) -> None:
            subprocess.run(["git", *args], cwd=repo, check=True)

        git("init", "-q")
        git("config", "user.name", "Review Map Demo")
        git("config", "user.email", "demo@example.test")
        git("config", "commit.gpgsign", "false")
        policy = repo / "retry.py"
        policy.write_text("def should_retry(status):\n    return status != 400\n")
        git("add", "retry.py")
        git("commit", "-qm", "Stop retrying bad requests")
        policy.write_text("def should_retry(status):\n    return status not in (400, 403)\n")
        (repo / "test_retry.py").write_text(
            "from retry import should_retry\n\n\ndef test_forbidden():\n"
            "    assert not should_retry(403)\n"
        )
        git("add", "retry.py", "test_retry.py")
        git("commit", "-qm", "Stop retrying forbidden requests")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "review_map",
                "show",
                "--repo",
                directory,
                "--base",
                "HEAD^",
                "--target",
                "HEAD",
                "--map",
                str(Path(__file__).with_name("retry.json")),
                *sys.argv[1:],
            ],
            check=True,
        )


if __name__ == "__main__":
    main()

# Contributing to Factory

Choose an [open issue](https://github.com/bigthonk/factory/issues) and check for an existing owner. Keep implementation, tests and a short run guide inside the issue's directory so other workers can proceed independently. Propose shared interface changes separately with a sample input and expected output.

Use synthetic examples. Keep live transcripts, credentials, deployment files, operator identities, private links and real telemetry out of issues, logs and patches. A contributor should be able to run the default checks offline with no accounts.

Include the acceptance criteria you verified, the exact commands you ran and any missing checks. Mark simulated results clearly. Run the starter tests from the repository root with `python3 -m unittest discover -s examples/replay`.

# Testing

Read when: you are running or writing tests.

- **Tests use `unittest`** and live beside the code as `test_<module>.py`.
- **Run the smallest relevant test from the code's own folder**, because modules import neighbours by bare name:

  ```
  cd tools/tasks
  python -m unittest test_engine
  ```

  `shared/` tests run from the repository root as modules: `python -m unittest shared.broker.test_request_broker`.
- **Run a whole folder** with `python -m unittest discover -s . -p "test_*.py"` from that folder. Some folders have two modules with the same name in different places, so run them file by file if discovery reports an import clash.
- **The end-to-end test** (`demo/test_demo.py`) copies the demo client to a temporary folder and runs the #go sweep through #hub. Run it after a change to #hub, #go, or any tool #go calls.
- **Use invented data.** `example.com`, `example.org`, `example.net`, and `.test` addresses and invented names. Never a real client's data, and never the real clients root: a test that needs one builds it in a temporary folder.
- **Mock at the hub boundary.** A caller's test patches `request_hub_capability` and checks what it asked for; a target's test calls its handler with an envelope. Neither needs the other tool.
- **A fixed bug gets a test** that fails without the fix.

# Driver template

Login: stays on your machine
Effort: passed as each harness's own flag, for the harnesses and levels in the table below; any other harness or level is refused

| Harness | Effort |
| --- | --- |
| `fake-harness` | `--effort <level>`, for low, medium, high, xhigh and max |
| `pi` | can't (pi sets its level with `--thinking`, not `--effort`, and the template maps no flag for it) |
| any other harness | can't (the template has checked no other harness's own `--help`) |

Driver: template
Abilities: start, wake, stop, effort

Part of [OpenWiz](https://openwiz.dev), the open source agent factory.

The smallest [driver v1](https://github.com/openwizdev/OpenWiz/blob/main/kernel/driver.v1.md): one Python file, standard library only. **Platforms:** Linux and macOS, Python 3.9 or later. It passes the [kit](https://github.com/openwizdev/OpenWiz/blob/main/kernel/driver-kit/README.md) and follows [driver package v1](https://github.com/openwizdev/OpenWiz/blob/main/contracts/driver-package.v1.md). Each turn of a run is a local process: `start` runs the first turn, `wake` runs another once the last one has ended, and `stop` ends every process the run's turns started (on macOS, every one it can find: see `stop` below). Runs are saved in `$OPENWIZ_TEMPLATE_STATE` (default `~/.local/state/openwiz-template`), each one before its first turn starts.

## Make your own in an hour

1. Click **Use this template** on [`openwizdev/driver-template`](https://github.com/openwizdev/driver-template) to create your own repository (recommended name: `<owner>/openwiz-driver-<name>`). Rename `template` in `VERSION`, the state folder's name, and the `Driver:` and `Abilities:` lines above.
2. **`command`**: the command line your harness runs a turn with, using its own signed-in login. It must never add a login or a token. The template calls the program named by `harness` with `--model`, its effort flag from `EFFORTS` (when the start carries an effort) and `-p`; map your harness names here. The template's `command` refuses to start any harness unless `OPENWIZ_TEMPLATE_LIVE=1` is set, which only a live check sets on purpose, and while a driver still holds that `command` (or any older template's launch line) the kit runs it only with a `--harness` from the kit's or this folder's `fixtures/`, behind no-op stubs for agent CLIs such as `claude` and `codex` first on its `PATH`: an unedited copy never starts a real harness.
3. **Effort** ([driver v1, Effort](https://github.com/openwizdev/OpenWiz/blob/main/kernel/driver.v1.md#effort)): the template lists `effort` in `can`, and `EFFORTS` declares each harness it passes effort to, with that harness's own flag and the levels it takes. It ships one row, its own test harness `fake-harness`, passed as `--effort <level>`. A start whose harness has no row, or whose level isn't in that row, is refused with `CANT_SET_EFFORT`, the contract's exact `next`, before anything is saved or started: so `pi`, which takes `--thinking` rather than `--effort`, is refused, never sent a flag it ignores. A start without `effort` passes none, so the harness runs at its own default. Add a row only for a harness whose own `--help` you have checked, with its exact flag and levels, never a nearby value, and keep the table above to exactly the rows in `EFFORTS`, with `can't (<why>)` for the rest.
   - **When your host can't set effort for any harness**, switch to the can't form: drop `effort` from `can` in `VERSION` (the driver then refuses the field as input, D1, exactly as for any unknown field), and replace the line under `Login:` and its table with `Effort: the host can't set it (<why>)`.
4. **`launch`, `running` and `end`**: how your host starts a turn, tells whether it still runs, and ends the run. For a remote host, call its own signed-in tool here, and return what `running` and `end` need. Keep the three rules they hold:
   - **`stop` ends everything it keeps.** Each turn runs under its own supervisor (`driver --turn`), a Linux child subreaper, so every process the turn starts stays under it, whatever session or environment it moves to. macOS has no subreaper: there the supervisor leads its own session and process group, looks at `ps`'s process table (pid, parent, group, state and start time, never an environment) every 0.2 seconds, and records in the run's state folder every process in its group or under it, by pid and start time. The harness writes to the turn's own output file in the state folder, which every process it starts inherits; about once a second, and before the supervisor exits, `lsof` names the processes holding that file open for writing, and the supervisor records them too. `end` signals all of those, and every process under them. A process that leaves the group, closes or redirects its output (as a daemon does), and is orphaned between two looks is out of reach on macOS. If `lsof` can't run, or fails other than by finding nothing, macOS uses only the turn groups and the recorded processes: a detached worker that was never recorded can survive, even while it holds the output open, and `stop` says on stderr that it could not check the run's output file. `end` signals all of them, even after the harness itself has exited, and answers only once every supervisor has exited, which it does when none of its processes is left. It ends them even when it can't save that the run is stopped, and then says so.
   - **One agent at a time.** A `wake` or a `stop` holds the run's lock from reading the run to saving it, and `wake` starts no turn while the last one runs: that agent is awake and reads the ticket itself.
   - **No run, no agent.** `start` and `wake` each save before they launch anything. A run is not wakeable until its first turn is saved. If a save fails after a launch, the driver ends that turn and says the outcome is unknown, never "retry".
5. Add `many-at-once` or `own-sandbox` to `can` only when your host does that.
6. Run the driver's tests and the pinned OpenWiz kit on fixtures: `python3 -I tools/check-fixtures.py`. It checks `schema.json` byte for byte against the OpenWiz commit in `kit-commit`, checks `Driver:` and `Abilities:` against `driver version`, copies the driver files into `drivers/<name>/` of that kit checkout, and runs `test_driver.py` plus all five kit checks against `fake-harness` and a local tracker file. Once fixtures pass, run the kit on a throwaway ticket on your real host.

Pull requests run `.github/workflows/ci.yml` with read-only permissions and no secrets, executing `tools/check-fixtures.py` and `test_fixture_ci.py` against the OpenWiz commit pinned in `kit-commit`.

Keep `schema.json` byte for byte identical to `kernel/driver-kit/schema.json` at `kit-commit` (checked directly by CI and the kit).

Its own tests (`test_driver.py`) run with `PATH` set to `fixtures/` and a folder of only the few system tools they use, never your own `PATH`, and stop with an error if a harness name such as `claude` or `codex` resolves anywhere outside `fixtures/`, even elsewhere in the repository: a real harness on your machine is never launched by a test. Keep that guard in any driver built from this template.

```sh
echo '{"repository":"example/site","ticket":7,"skill":"build-ticket","harness":"claude","model":"opus"}' \
  | adapters/template/driver start          # {"error": "the template starts no harness unless OPENWIZ_TEMPLATE_LIVE=1 is set", "next": "write your own command for your harness, or set OPENWIZ_TEMPLATE_LIVE=1 on purpose for a live check"}
adapters/template/driver schema             # every command's JSON Schema
```

## Import

`tools/import/import-driver.py` moves one driver that already lives in OpenWiz into a new repository made from this template, with its commits and authors intact. It fetches one full ref from OpenWiz (`refs/heads/main` or `refs/pull/<N>/head`, so a same-named tag can never stand in), rewrites every commit that touched the driver's folder so that folder becomes the repository root (author, committer, dates and message kept; signatures dropped), and joins that history onto your template commit with one merge commit on a new branch. Nothing outside the folder is carried, so a pull request's kernel-side changes (CI row, release list, import paths) stay behind. Standard library and `git` 2.38 or later only.

```sh
# a merged driver: its folder's history on OpenWiz main
python3 -I tools/import/import-driver.py --source https://github.com/openwizdev/OpenWiz.git \
  --ref refs/heads/main --folder adapters/<name> --branch import/<name>
# an open pull request: its branch's history for the same folder, joined onto the import above
python3 -I tools/import/import-driver.py --source https://github.com/openwizdev/OpenWiz.git \
  --ref refs/pull/<N>/head --folder adapters/<name> --onto import/<name> --branch import/<name>-pr<N>
```

A move ticket pushes the first branch as `main` (the driver's own files replace the template's files of the same top-level name; the template's CI, `tools/` and `kit-commit` stay), then opens the second as the driver's first pull request. Both imports rewrite the same commits to the same ids, so the pull request shows only that branch's own commits. The tool writes one new branch and nothing else (git keeps the fetched objects until its next `gc`, but only that branch is ever pushed): it refuses an existing branch, a folder missing at the ref, or a pull request that conflicts with `--onto`, and leaves every ref as it was, so a failed run can be retried as is. `--timeout` (default 900 seconds) bounds the whole run. Its tests use local fixture repositories and no network: `python3 -I tools/import/test_import.py`.

## Receipt

After tagging and publishing a release `v<major>.<minor>.<patch>` and listing the driver in `openwizdev/WizMarket`, run the receipt tool from a clean checkout of that exact tag on your own machine, using your own signed-in harness and `gh` logins:

```sh
python3 -I tools/receipt/receipt.py \
  --listing <listing-id> \
  --host <real-host> \
  --tag v1.0.0 \
  --ticket-repo <owner/throwaway-repo> \
  --ticket <number> \
  --harness <harness> \
  --model <model>
```

The tool checks `schema.json` and the README against the pinned OpenWiz commit in `kit-commit`, runs all five checks of `kernel/driver-kit/kit.py` on your throwaway ticket, and writes the 14-line WizMarket v1 receipt to `~/.local/state/openwiz-receipts/receipts/<listing>/<YYYY-MM-DD>-<commit12>.txt` (override with `--out <dir>`, never overwriting an existing receipt). Pass `--receipt-only` to stop after writing the local receipt.

Before attaching `receipt.txt` to the GitHub release or opening the WizMarket pull request, the tool verifies the GitHub release tag and existing WizMarket listing, shows the exact receipt and planned actions, and asks you to type `yes`. Without an exact `yes`, nothing is attached and no pull request is opened. The throwaway repository and ticket never appear in the receipt or the pull request.

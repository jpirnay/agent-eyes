# Using the Agent Eyes hardware bench

When asked to inspect a device, run the harness on the Mac or Linux computer connected to its USB camera and serial port. Start from that host's repository root. For a remote bench, use the SSH destination and checkout path supplied by the user or their environment. See [Capture over SSH](README.md#capture-over-ssh) for the client commands.

Example test request

> Photograph the device and tell me what its screen shows. Then run the firmware command I provide, take a second photo, and tell me whether you see the expected change.

## Observe the screen

```sh
run_dir=$(mktemp -d)
./agent-eyes devices
./agent-eyes frame -o "$run_dir/before.jpg"
```

Check the exit status and open the JPEG with your image viewer. If multiple cameras or serial ports are listed, select the intended device using the name, ID, or port path returned by `devices`. An empty `ports` list can indicate that the board needs power or a USB data connection. Camera-only capture works independently.

If the top of the display points left in the photo, run `./agent-eyes rotate right`. If it points right, use `rotate left`. Capture a fresh frame to verify. The setting persists for the account used to run the harness, including over SSH.

By default (`--mode detail`), the web viewer and SSH captures use the highest-resolution camera video format. At the default 1× zoom the IPEVO V4K delivers 3264 × 2448 pixels, or 2448 × 3264 when rotated a quarter turn.

For a close-up, put `--zoom` before the subcommand. It crops the center of the frame and accepts decimal factors from 1 to 8. Use the same factor for before and after comparisons. Zoom applies to one invocation, so a separate viewer or SSH command can use a different factor.

```sh
./agent-eyes --zoom 1.5 frame -o "$run_dir/closeup.jpg"
./agent-eyes --zoom 1.5 view
```

For a persistent SSH session, start it with `./session-call start ssh -T "$BENCH_HOST" "'$BENCH_CLI' --zoom 1.5 session"`. In the viewer, set **Zoom** and press **Apply** to change just that tab. For calibrated taps, keep all four screen corners in view and confirm the outline at that zoom. The browser stores separate calibrations for each zoom level and camera mode.

## Send an action and inspect the result

Use the command and expected result from the user's test case or the installed firmware's documentation. For a local test, set `FIRMWARE_COMMAND` to that command before running the step.

```sh
./agent-eyes --read-time 1 step "${FIRMWARE_COMMAND:?Set FIRMWARE_COMMAND first}" -o "$run_dir/after.jpg" 2>"$run_dir/serial.json"
```

Give slow displays time to refresh with `--settle 2` before `step`. Open the new JPEG, compare it with the expected result, and report what you saw with the frame path. If a step fails after sending, capture a fresh frame before deciding whether to repeat it.

For a series of actions or dynamically generated commands over SSH, use `session` to keep the port open. Send one JSON object per line, inspect each reply, and choose the next action from the feedback. For example, `{"id":1,"op":"frame"}` returns a JPEG in `frame.base64`. See the [README](README.md#serial-and-session-interface) for the protocol and a decoding example.

## Keep the serial port open across tool calls

Each shell call an agent makes is separate, so nothing holds `session` open between them, and reopening the port can reset the device. `session-call` keeps one session running in the background and sends it one request per call.

```sh
./session-call start ssh -T "$BENCH_HOST" "'$BENCH_CLI' session"
./session-call step "${FIRMWARE_COMMAND:?}" --settle 2 --read-time 2 -o after.jpg
./session-call frame -o now.jpg
./session-call stop    # release the port before flashing
```

Each call prints the reply as one JSON line, with `frame` replaced by the saved path. State lives in `$AGENT_EYES_SESSION_DIR` (default `./.session`). In zsh, quote each command as one argument: an unsplit variable silently sends the wrong text.

For CrossPoint taps, use the firmware framebuffer or the calibrated camera viewer (`view --tap`). Raw camera fractions include the bezel and perspective distortion.

## Film a transition

A still cannot show how a change looks while it happens (a flash, a crossfade, ghost text fading). `record` keeps every camera frame for a few seconds and sends the firmware command once the camera is rolling:

```sh
./session-call record "${FIRMWARE_COMMAND:?}" --duration 2 -o turn/
```

Use `./agent-eyes --mode motion record --duration 2 -o turn/` for 1080p at 30 fps. With a running serial session, use `./session-call record --mode motion --duration 2 -o turn/` or include `"mode":"motion"` in a JSON request. Mode changes apply before recording starts. Use detail mode for small text and motion mode for transitions.

Recordings default to half the cropped width and height. Add `--scale 1` to the record command to keep all pixels in the crop.

The frames are `turn/<index>-<ms>.jpg` at the camera's rate (up to 15 fps at full resolution on the IPEVO V4K). Compare each frame with the first and last to time the change, and look at the frames in between for flashes or leftover content. Rebuilding the camera helper (any change to `camera/main.swift`) resets the Mac's camera permission unless `camera/signing-setup` has been run on the hardware host; then run `authorize` and click Allow on its desktop.

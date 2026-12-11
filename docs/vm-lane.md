# The `vm` lane

A `vm` job runs in a macOS virtual machine cloned for it from a golden image and deleted when it ends. Use it for
what a shared Mac account cannot give you: a logged-in GUI session, screen recording and accessibility grants, a
machine nobody else's job has touched, or a different macOS version from the host's.

It uses [Lume](https://github.com/trycua/cua/tree/main/libs/lume) (MIT) on Apple Silicon, which runs macOS guests
through Apple's Virtualization framework. Like the `macos` lane, it runs in an Oarbank host session, because the
Virtualization framework cannot run inside the module sandbox.

> **Not verified yet.** A host-session account is never logged in and has no password. On macOS 15 and later the
> Virtualization framework may need an unlocked login keychain, and perhaps a GUI session, for that account. If VMs
> fail to start from a host session on your Macs, the `vm` lane needs a dedicated auto-login account per Mac (only one
> account per Mac can auto-login). Treat this lane as experimental until that is settled.

## How a job runs

1. `lume clone <vm_image> oarci-<job-id>`: a copy-on-write clone, seconds on APFS.
2. `lume run --no-display`, then wait for SSH (up to four minutes).
3. Copy the checkout in with `rsync` and run the job's script over SSH as `vm_user`, with the same variables as other
   lanes.
4. Stop and delete the clone, whatever happened. If the runner itself is killed, the next job on that node sweeps
   leftover `oarci-*` VMs.

## Limits

- macOS allows **two macOS guests per host** at a time (its licence and the Virtualization framework both enforce
  it). Give `vm` jobs enough memory (`mem_gb`, or `lanes.vm.mem_gb`) that two of them plus the host fit.
- A golden image is 30–80 GB depending on Xcode. Put it on the node's fastest disk with room for clones
  (copy-on-write clones only grow by what the job writes).

## Building the golden image

Do this once per node class (or build once and copy the image directory to each `vm` node):

```bash
brew install trycua/tap/lume                       # on the node
lume create oarbank-ci-macos --os macos --ipsw latest --cpu 6 --memory 12GB --disk-size 120GB
lume run oarbank-ci-macos                          # finish Setup Assistant in the window
```

In the guest:

1. Create the account jobs run as (the `vm_user` setting, default `admin`), turn on automatic login for it, and turn
   off sleep and the screen saver.
2. **Remote Login** on (System Settings → General → Sharing). Add the public half of a new key pair to that account's
   `~/.ssh/authorized_keys`. The private half becomes the module secret:
   ```bash
   ssh-keygen -t ed25519 -N '' -f oarbank-ci-vm -C oarbank-ci-vm
   oarbank secret set ci vm_ssh_key < oarbank-ci-vm
   ```
3. Install Xcode and the simulator runtimes your jobs need, `sudo xcodebuild -runFirstLaunch`, accept the licence.
4. Install the command-line tools jobs expect (Homebrew, rustup, Node …), or leave that to the profiles' setup.
5. Grant what GUI tests need, ahead of time: Screen Recording, Accessibility and Automation for the test runners
   (System Settings → Privacy & Security). Grants made in the golden image carry into every clone.
6. Shut the guest down cleanly. The image is ready; every job starts from this state.

Then tell the module its name and account if they differ from the defaults:

```bash
oarbank settings set vm_image oarbank-ci-macos --module ci
oarbank settings set vm_user admin --module ci
```

## Updating the image

Run the golden image, update (macOS, Xcode, tools), shut it down. Jobs already running keep their clones; new jobs
clone the updated image. To roll out without downtime, build the new image under a new name and switch `vm_image`.

## Security notes

- The SSH key only reaches VMs cloned from your image, on the node's private VM network.
- A VM is deleted after every job, so nothing a job does survives it, but the golden image is shared: do not put
  long-lived credentials in it.
- Public repositories may use the `vm` lane (it is in the default `public_lanes`) because every job gets its own VM.
  Remove it from `public_lanes` if you would rather not.

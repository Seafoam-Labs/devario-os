# Devario system integration

This package owns `devario-gpu-run`, GPU setup and hotplug services, the
graphics-session helper, greeter systemd drop-ins, the installed greeter
template, eGPU module settings, and UWSM environment defaults. `files.tsv`
lists every installed path and mode. The ISO installs these files from the
package; it must not carry competing copies in `iso/airootfs`.

`devario-desktop` in Aqueous continues to own desktop dependencies and
`/etc/xdg/aqueous/session.toml`. It requires this package starting with
1.0.5-2. The live ISO's `late-airootfs` greeter overrides remain intentional:
Calamares restores the packaged installed greeter template on the target.
Driver selection and optional NVIDIA installation policy are unchanged.

## Rendering preference

Release 1-4 reads `/etc/devario/gpu-policy.json` for both the greeter and the
desktop. The default `{"render_preference":"chassis"}` prefers integrated
graphics on portable, laptop, notebook, tablet, convertible and detachable
chassis, and dedicated graphics on recognized desktop chassis. Virtual machines,
missing DMI data and unknown chassis retain Aqueous's automatic selection.
This does not rely on GPU vendor, card numbering, battery presence or dock state.

Set `render_preference` to `auto`, `integrated` or `discrete` to override chassis
detection for both sessions. The configuration is a package backup file, so
upgrades preserve local changes. An explicit `AQUEOUS_RENDER_GPU_PREFERENCE`
environment value takes precedence over the file; `auto` disables the chassis
preference. Invalid or unreadable configuration safely uses `auto` and logs why.

Requires an Aqueous source release containing the rendering-preference support.
The compositor ranks Vulkan devices by their reported type, tries other hardware
if the preferred GPU is absent or fails initialization, and retains explicit
`WLR_RENDER_DRM_DEVICE` restrictions. Application policy remains separately
controlled by `AQUEOUS_GPU_POLICY=follow|inherit`, with `follow` using the actual
successful renderer. `devario-gpu-run` still selects another GPU per application.

For NVIDIA offload from Aqueous, use `devario-gpu-run nvidia -- COMMAND [ARG ...]`.
For Steam launch options, use `devario-gpu-run nvidia -- %command%`.
The helper clears inherited GPU selectors and driver filters before selecting
NVIDIA, including the restrictive Mesa selector exported by `follow` policy
that can conflict with `prime-run`. No session-policy change or logout is needed.
Use `devario-gpu-run --list` to list available GPUs; Mesa GPUs are selected by
PCI address instead of `nvidia`.

Neither helper nor compositor automatically sets `WLR_DRM_DEVICES`: doing so
would restrict display discovery and disable wlroots GPU hotplug monitoring.
Explicit user device lists remain supported. External monitors on another GPU
remain eligible, and attaching a GPU does not migrate the running compositor.
Start a new session to reevaluate rendering preferences. Inspect the greeter or
user compositor journal for `graphics-session`, `Vulkan render preference`,
candidate attempts and `gpu-selection` identity messages. Physical hybrid and
desktop testing is still required before publishing a release.

## Per-application Zink

Release 1-8 adds Zink (OpenGL over Vulkan) for one OpenGL application:

```sh
devario-gpu-run zink -- COMMAND [ARG ...]
```

`zink` requests Mesa for GLX and EGL and selects the Zink loader driver. It
passes inherited Vulkan driver and device selectors through without selecting
a GPU itself. It leaves the desktop session and any inherited virtio-specific
`LIBGL_KOPPER_DRI2` setting unchanged.

The application needs Mesa with Zink, the Vulkan loader, and a compatible
Vulkan driver for its architecture (including 32-bit libraries for 32-bit
apps). If EGL fails to initialize, check that the Mesa vendor manifest
`/usr/share/glvnd/egl_vendor.d/50_mesa.json` is visible to the application. See
[Mesa's Zink documentation](https://docs.mesa3d.org/drivers/zink.html).
Check for `zink` and the intended GPU in the OpenGL renderer reported by the
applicable probe (compare with the same probe without the wrapper):

```sh
devario-gpu-run zink -- glxinfo -B                   # X11 / Xwayland
devario-gpu-run zink -- eglinfo -B -a gl -p wayland   # Wayland
```

For an OpenGL game in Steam, the launch option is
`devario-gpu-run zink -- %command%`. Steam runtime and 32-bit launches have not
been verified. This mode is for OpenGL, not a replacement for DXVK or
VKD3D-Proton, which already use Vulkan.

## Disk-backed temporary files

Release 1-5 runs a one-time migration from both `post_install` and
`post_upgrade`. It masks `tmp.mount` for the next boot so `/tmp` uses the
underlying root filesystem. It never unmounts the active `/tmp`, deletes its
contents, or reboots. The update prints a reminder to copy needed files out of
RAM-backed `/tmp` before rebooting. Live media still has RAM-backed storage.

The migration records its outcome in
`/var/lib/devario/migrations/disk-tmp-v1`. Later package updates leave this
policy alone, including if an administrator subsequently unmasks `tmp.mount`.
An explicit `/tmp` entry in `fstab`, a symlinked `/tmp`, or a custom local mount
unit/drop-in is preserved and recorded as skipped. Failed migrations do not
write the marker and can retry on the next package update. The mask and marker
are local state, not package-owned payload files.

Build, sign, and publish version 1-5 through the normal `devario-core` release
workflow. Existing users receive the migration with
`sudo shelly upgrade standard`; it takes effect after their next reboot.
To restore tmpfs afterward, run `sudo systemctl unmask tmp.mount` and reboot.

## default applications

release 1-7 uses Coral for text, config, source and build files, falling back to Coral Git; matching desktop associations are required.

## Build and release

1. Deploy Shelly CLI 3.1.9 or later with `shelly_migrate` support and the RLPM backend.
2. Build with that Shelly, sign, and publish `devario-system-integration` 1-8 in `devario-core`.
3. Build a new Aqueous source release through its normal packaging workflow and
   publish all six desktop outputs together. The older v1.0.5 tag predates the GPU
   preference implementation; advance the existing recipes to the new release.
4. Rebuild the ISO with the new integration package in its staged repository.

From the OS checkout, review and build with Shelly:

```sh
shelly build --review-only --json packages/devario-system-integration/PKGBUILD
shelly build --isolated packages/devario-system-integration/PKGBUILD
```

The alternative recipe in `devario-custom-packagbuilds/devario-installer/`
must be kept synchronized. The OS build scripts include this package too.

## Existing installations: one-time adoption

Release 1-3 declares `shelly_migrate` entries for every exact destination in
`files.tsv`, with `from: unowned` and `optional: true`. During installation,
Shelly/RLPM adopts existing unowned files in place, preserving their contents,
permissions and ownership attributes. Missing paths receive the packaged files
normally, so clean installations still work. The three UWSM environment files
also retain the package's backup policy. The declarations are included in
`.SRCINFO` and become `shelly.migration.v1` metadata in the built archive.

Update Shelly first, then start a new transaction for integration; upgrading
Shelly as a dependency cannot update the already-running package manager.
With the supporting Shelly CLI and RLPM backend active, install the published
integration and desktop packages normally:

```sh
sudo shelly install standard devario-system-integration devario-desktop
```

Review the adoption preview before confirming. This release targets unowned
ISO files only. A path owned by another package, including
`devario-aqueous-desktop`, is not an unowned file: the declaration fails rather
than silently taking it over. `optional` permits absent paths, not ownership
mismatches. Existing files already owned by `devario-system-integration` skip
unowned adoption and follow normal upgrade and backup rules.

Adoption preserves old helpers as well as configuration files on that first
transaction. Subsequent upgrades or reinstalls apply the current packaged
helpers normally; UWSM configuration changes still follow the backup policy.
Do not use a blanket overwrite to bypass a failed ownership check.

The source-only `migrate-overlay.py` is retained for historical recipes that
predate package-declared migration. It removes unowned files before installing
replacement bytes, so it is not the in-place preservation workflow for 1-3.
The current workflow does not require running that helper or an install hook
to resolve file ownership.

After adoption, future integration releases arrive through
`sudo shelly upgrade standard`. Bump this recipe's release and regenerate
checksums/`.SRCINFO` whenever its files change. UWSM environment files are
marked as backups so later upgrades preserve local edits through `.pacnew`.
Installation enables GPU hotplug for the next boot without restarting the
active greeter or compositor.

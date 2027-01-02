# usbipadm

`usbipadm` automatically attaches all available USB/IP devices exported by
one remote host. It uses the standard Linux `usbip` utility for listing and
attaching devices; it does not replace `usbipd`.

## Build and install

Requires Linux, a C++17 compiler, CMake, and the `usbip` utility in `PATH`.
Python 3 is needed only for tests.

```sh
cmake -S . -B build -DCMAKE_INSTALL_PREFIX=/usr
cmake --build build
ctest --test-dir build --output-on-failure
sudo cmake --install build
```

On the server, start `usbipd` and bind each device to `usbip-host`, for
example with `usbip bind --busid 1-2`. On the client, load `vhci_hcd` and
ensure it is loaded at boot. Edit the installed `/etc/usbipadm.conf` for your
server (installation preserves an existing configuration):

```sh
sudoedit /etc/usbipadm.conf
```

`remote` is a hostname or IPv4/IPv6 address. `interval` is the retry delay in
seconds (1–10, default 3). Lines beginning with `#` and blank lines are
ignored. The file is read as data, not as a shell script.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now usbipadm.service
sudo journalctl -u usbipadm -f
```

The service needs permission to attach devices, normally root. USB/IP has
**no authentication or encryption**: use a trusted network or a separately
secured tunnel. Auto-attaching all exports also means trusting every device
offered by that host.

## Operation

On each scan, `usbipadm` checks `usbip port`, runs `usbip list --remote=HOST`,
and attaches available devices not already imported from that host. It checks
host, TCP port and remote bus ID; hostnames resolving to the same address are
treated as the same host. If `usbip port` fails or any imported device lacks
its connection record, attachment is deferred rather than risking a duplicate.
Run as root so the standard `/run/vhci_hcd` records are readable.

The check and attach are not atomic; the server must reject simultaneous
imports. Standard `usbipd` also excludes imported devices from its available
list. Failed attachments and newly available devices are retried on the next
scan; a replugged device must be exported by the server again.

At startup the service records and logs devices already attached from the
configured host. It reports attachments and detachments as
`usbipadm: attached HOST/BUSID PRODUCT (VID:PID)`, when the product description
is available. Port scan failures are not treated as detachments; changes while
the service is stopped cannot be reported. The routine `usbip` message for an
empty remote device list is suppressed, while other diagnostics remain visible.

Configuration is read once at startup. Restart the service to apply changes.
On a graceful stop, the service detaches devices it attached during that run.
Devices already attached at startup are left alone. A restart detaches and
then reattaches managed devices. Cleanup is best-effort: an abrupt kill,
missing port information, or a failed `usbip detach` may leave devices attached.
The utility does not expose a persistent attachment identity; external
detachments and port reuse between scans can make ownership ambiguous.
Use `usbip port` and `usbip detach --port=PORT` to manage those manually.
If a device remains exported while the service is running, a manual detach
may be followed by reattachment. Removing the configuration does not affect
a running service or detach devices.

`--config FILE` overrides the default path. Each `usbip` invocation has a
15-second timeout. The client parses the standard
Linux `usbip list --remote` output, whose remote listing is not provided in
the utility's parsable format.

## License

MIT; see [LICENSE](LICENSE).

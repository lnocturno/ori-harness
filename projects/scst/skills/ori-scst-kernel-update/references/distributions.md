# Verify SCST distribution kernel updates

Read `scripts/kernel/rhel-rpm-functions` and `scripts/kernel/kernel-functions`
at the pinned SCST commit. Follow the runner's package naming, repository
paths and architecture. Use official indexes or repository metadata for
the exact entry in `ABT_KERNELS`.

- **Rocky Linux** — Check the selected minor release under the
  [active mirror](https://download.rockylinux.org/pub/rocky/) and
  [vault](https://dl.rockylinux.org/vault/rocky/). Look under
  `BaseOS/source/tree/Packages/k/` or `Packages/`. A missing active minor
  may have moved to the vault.
- **Oracle UEK** — Find the matching Oracle Linux major in the
  [Oracle repositories](https://yum.oracle.com/). Select the entry's UEK
  generation and inspect `index_src.html` for `kernel-uek` source RPMs.
  A single OL major can have multiple baselines. Match the repository
  recorded by the RPM target where one exists.
- **AlmaLinux and CentOS** — Include the exact release's vault in a full
  refresh. Check for final updates under the same kernel baseline and
  package variant. Exclude `centos.plus` and unrelated variants.

Compare RPM version and release with RPM tooling or repository metadata.
For example, `553.174.1.el8_10` follows `553.el8_10`. Restrict candidates
to the intended `kernel` or `kernel-uek` package. Keep EOL entries.

Confirm the source RPM at a runner-supported URL. For each RPM CI target
also confirm the matching binary kernel and development package versions
in the configured repositories. Rocky development packages may be in
AppStream. Use repository metadata and HTTP HEAD requests to avoid
downloading large packages. Leave unconfirmed entries unchanged and report
which source or binary package could not be verified.

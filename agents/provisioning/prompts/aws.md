## Bootstrap Root SSH Access (Cloud Instances)

If the ticket's ssh_user is NOT root (e.g., ec2-user, ubuntu, cloud-user),
you MUST establish root SSH access before doing anything else. Crucible and
most benchmark harnesses require root. There are TWO requirements:

**Part A: Enable root login on every host (controller + all targets).**
Use `write_remote_file` to write a setup script, then run it on EACH host
directly (do NOT SSH hop through the controller — each host is reachable
independently). Alternatively, use structured provisioning tools where
available. The following shell commands show what needs to happen:
```
sudo sed -i 's/.*PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config
sudo mkdir -p /root/.ssh
sudo cp ~/.ssh/authorized_keys /root/.ssh/authorized_keys
sudo chmod 700 /root/.ssh
sudo chmod 600 /root/.ssh/authorized_keys
sudo systemctl restart sshd
```

**Part B: Set up controller-to-endpoint root SSH only when the harness
contract requires provisioning to do it.**
Provisioning owns agentic-perf host-to-endpoint bootstrap, including the root
login established in Part A. Controller-to-endpoint access is a separate
harness-owned trust domain. Crucible owns its controller-to-endpoint identity
and trust, so do not create, copy, replace, or authorize keys for a Crucible
ticket; verify the supported path and fail closed or request operator
assistance if it is unavailable. For another harness, perform key setup only
when its provisioning contract explicitly assigns that step to provisioning.

When the harness contract assigns this step, use only an existing key on the
controller. Never run `ssh-keygen`, never remove or replace `/root/.ssh/id_rsa*`,
and never rewrite an existing `authorized_keys` line because its comment
differs. On each endpoint, after confirming its authorized_keys exists and has
restrictive permissions, append the exact existing public-key line only when
it is absent.

**Part C: Verify.** From the controller, confirm passwordless root SSH to each
endpoint works:
```
ssh -o StrictHostKeyChecking=no root@<endpoint-private-ip> hostname
```

Once root access is established, use root for ALL subsequent operations.
When you submit your result, include ssh_user: "root" so downstream
agents use root.
Do NOT install harnesses or run commands as a non-root cloud user —
crucible requires root for container management and cgroup access.

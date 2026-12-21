# make_seccomp.py: builds docker/seccomp-bwrap.json from Docker's default seccomp profile.
# Docker's default profile only lets a container create namespaces and mount when it holds
# CAP_SYS_ADMIN, and it blocks pivot_root. bubblewrap needs those to build OPM's sandbox as an
# ordinary user, so this profile allows exactly these syscalls for everyone and keeps every other
# rule of the default as it is:
#     clone (with namespace flags), unshare, setns, mount, umount, umount2, pivot_root
# The container still gets no extra capabilities and is not privileged.
#
#   curl -sSfLo /tmp/default.json https://raw.githubusercontent.com/moby/profiles/main/seccomp/default.json
#   python3 docker/make_seccomp.py /tmp/default.json docker/seccomp-bwrap.json
import json, sys

src, dst = sys.argv[1], sys.argv[2]
prof = json.load(open(src))
NEED = ["clone", "unshare", "setns", "mount", "umount", "umount2", "pivot_root"]

rules = []
for r in prof["syscalls"]:
    names = [n for n in r["names"] if n not in NEED or r["action"] != "SCMP_ACT_ALLOW"]
    if "clone" in r["names"] and r.get("args"):
        continue          # the flag-masked clone rules: replaced by the plain allow below
    if names:
        rules.append({**r, "names": names})
rules.append({"names": NEED, "action": "SCMP_ACT_ALLOW",
              "comment": "OPM: let bubblewrap build its sandbox without CAP_SYS_ADMIN"})
prof["syscalls"] = rules
json.dump(prof, open(dst, "w"), indent=1)
print(f"wrote {dst}: {len(rules)} rules")

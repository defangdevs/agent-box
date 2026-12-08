// agent-box on Azure - the Bicep twin of deploy/aws/lightsail-template.yaml.
//
// One Ubuntu 24.04 VM that STAYS Ubuntu: Nix is installed as a plain package
// manager, the pinned runtime profile brings the agent CLIs, tmux, ttyd and
// Caddy, and `agentbox apply` renders the users, units, sudoers, Caddyfile and
// first-boot secrets. No image build, no reboot.
//
// Canonical source. Compile to agent-box.json with:
//   az bicep build --file agent-box.bicep
// CI verifies the committed JSON matches; do not edit the JSON by hand. The
// JSON is what the README's "Deploy to Azure" button hands the portal.
//
// Three deliberate differences from the AWS template, all forced or enabled by
// the platform:
//
//   1. No wait-condition handshake. CloudFormation reports CREATE_COMPLETE the
//      moment the instance exists, so the AWS bootstrap ends with
//      `agentbox signal <handle>` against a WaitCondition. An ARM deployment
//      does not finish until the VM extension reports its provisioning state,
//      and a non-zero exit from the script fails the deployment. The extension
//      IS the wait condition, so the handshake is gone.
//   2. The web password is not world-readable. The Lightsail launch script
//      carries the plaintext password to anyone holding lightsail:GetInstance.
//      Here the whole bootstrap lives in the extension's `protectedSettings`,
//      which ARM encrypts with the VM's own certificate and never returns from
//      the API - not from `az vm extension show`, not from deployment history.
//   3. A credential is mandatory. Azure rejects a Linux `osProfile` carrying
//      neither an SSH key nor an admin password, even with SSH closed at the
//      NSG. The debug account gets a separate generated password by default;
//      authenticationType / adminPasswordOrKey still allow an explicit key.

@description('Linux user that owns the agent sessions, and the login name for the browser terminal.')
@minLength(1)
@maxLength(32)
param userName string = 'workspace'

@description('Password for the browser terminal, 16-64 characters. Any character is safe: it reaches the bootstrap base64-encoded, so nothing in it can break out of the shell literal it lands in. Hashed with argon2id on first boot, so the plaintext never lands on the box\'s disk, and it travels in the extension\'s encrypted protectedSettings rather than in readable instance metadata. Change it later from the box\'s own settings page.')
@secure()
@minLength(16)
@maxLength(64)
param webPassword string

// Portal handover (issue #593). Both OPTIONAL and both needed: the module
// serves no handover route unless each is set, so leaving them empty (the
// default) behaves exactly as before they existed.
//
// There is deliberately NO key parameter: the box fetches the portal's
// signing keys from <portalIssuer>/.well-known/jwks.json and caches them, so
// a rotation is the portal's business alone and no public key is committed
// here.
//
// portalUser is the per-BOX value and the point of the issue: a correctly
// signed token proves only that the portal issued it, never who it is FOR,
// because the portal signs every account's tokens with one key. This is what
// makes the box refuse somebody else's valid token, and it must arrive
// out-of-band at provisioning -- a token must never be able to tell a box
// whose it is.
@description('Portal account id (the handover token\'s `sub` claim) this box is instantiated for. The box admits a handover token only when `sub` matches this, so another account\'s valid token is refused. Empty (the default) disables portal handover entirely.')
@maxLength(256)
param portalUser string = ''

@description('The portal\'s own issuer URL, compared exactly against the token\'s `iss` claim, and where the box fetches the portal\'s published signing keys (<issuer>/.well-known/jwks.json). Whatever the portal uses -- this is NOT a Defang hostname. Empty (the default) disables portal handover entirely.')
@maxLength(512)
param portalIssuer string = ''

@description('Destination of the portal link on the unauthenticated 401 page, including a per-box path if needed. Empty uses the portal issuer origin. Public HTTP(S) URL only; no credentials or private account identifiers. Requires a runtime supporting web.portalRedirectUrl when using a prebuilt image.')
@maxLength(2048)
param portalRedirectUrl string = ''

// The picker annotates each value with vCPU/RAM/price because the portal's
// generated form renders allowed values verbatim - there is no separate label
// field, exactly as with the Lightsail template's BundleId. Only the first
// token reaches Azure; everything from the first space on is decoration.
//
// Azure has no Lightsail-style bundle: compute, disk and the public IPv4 are
// three separate line items, so the prices below are the COMPUTE half only
// (westus3, the cheapest region for Ampere). Add ~$2.40/mo for the default
// 32 GiB Standard SSD and ~$3.65/mo for the static IPv4.
//
// 4 GiB is the floor here rather than the 2 GiB the AWS template allows: the
// B2pts_v2 (1 GiB) and B2pls_v2 (4 GiB) are the only two 2-vCPU Ampere sizes,
// with nothing in between, and 1 GiB does not survive substituting the
// profile.
@description('VM size (the id before the parenthesis; specs and compute-only westus3 price shown for convenience). ARM Ampere is cheaper than x64 at every RAM tier - the x64 size is here for regions with no Ampere capacity.')
@allowed([
  'Standard_B2pls_v2 (2 vCPU / 4 GiB / ARM Ampere / ~$21.90 mo)'
  'Standard_B2ps_v2 (2 vCPU / 8 GiB / ARM Ampere / ~$30.66 mo)'
  'Standard_B4pls_v2 (4 vCPU / 8 GiB / ARM Ampere / ~$43.80 mo)'
  'Standard_B4ps_v2 (4 vCPU / 16 GiB / ARM Ampere / ~$61.32 mo)'
  'Standard_B2als_v2 (2 vCPU / 4 GiB / x64 AMD / ~$24.82 mo)'
])
param vmSizeChoice string = 'Standard_B2pls_v2 (2 vCPU / 4 GiB / ARM Ampere / ~$21.90 mo)'

// 32, not 30: Standard SSD is billed by tier, and 30 and 32 GiB both land in
// E4 (~$2.40/mo). Anything from 33 to 64 GiB costs E6 (~$4.80/mo), so a value
// between the two buys nothing. A fresh box uses ~6 GiB including the 2 GiB
// swapfile, leaving ~24 GiB for the agent's work.
@description('OS disk size in GiB. Billed by Standard SSD tier: 32 (E4, ~$2.40/mo) and 64 (E6, ~$4.80/mo) are the only two values worth picking at the low end. Unlike a Lightsail bundle this is resizable later (stop the VM, grow the disk, grow the filesystem) - so start small.')
@minValue(30)
@maxValue(2048)
param osDiskSizeGB int = 32

@description('Deployment-specific instructions APPENDED to the box\'s AGENTS.md (the agent\'s standing instructions), below the built-in platform guide. Empty = just that guide.')
param agentsMd string = '''
## This box (Azure)

- This is an Azure Linux VM running Ubuntu with agent-box installed through
  Nix. The OS disk persists but RAM does not: a reboot or a
  deallocate/start loses the live tmux session, so save working context to
  disk under your home. The public IP is a Standard SKU static address, so
  the public address (and your URL) survives a stop/start.
- Your URL uses that static IP directly with a Let's Encrypt certificate. It is stable, but
  always read $AGENT_BOX_URL rather than hard-coding it.
- The base OS is ordinary Ubuntu: apt and unattended-upgrades own it, and
  the Azure portal's serial console works (boot diagnostics are on).
  agent-box itself never calls apt - it lives in the Nix profile
  /nix/var/nix/profiles/agent-box.
- Low on disk? The OS disk is resizable: deallocate the VM, grow the disk in
  the portal or with `az disk update --size-gb`, start it, then grow the
  filesystem. Scheduled nix garbage collection reclaims store space in the
  meantime.
'''

@description('Flake reference the runtime profile is installed from. Pin it to a revision (github:defangdevs/agent-box/<sha>) for a reproducible box; the bare ref tracks the default branch. The AWS 1-click templates get this pinned at publish time; the Azure button serves the committed template straight from GitHub, so pinning here is yours to do.')
param agentBoxFlakeRef string = 'github:defangdevs/agent-box'

@description('Nix installer. The Determinate installer is used deliberately: it supports SELinux (so the same script serves RHEL), survives distro upgrades, and enables flakes out of the box.')
param nixInstallerUrl string = 'https://install.determinate.systems/nix'

@description('Optional: the resource id of a Compute Gallery image version to deploy from, instead of the stock Ubuntu marketplace image. The image must match the architecture of vmSizeChoice.')
param imageId string = ''

@description('The selected gallery image contains the agent-box runtime profile at /nix/var/nix/profiles/agent-box. When true, first boot verifies and uses it instead of resolving and installing agentBoxFlakeRef. Only set this for a trusted immutable image built at the same agent-box revision.')
param imageIncludesRuntime bool = false

@description('Source range allowed to reach the terminal (and SSH). A CIDR, or an Azure service tag such as Internet.')
param allowCidr string = '0.0.0.0/0'

// DNS aliases never replace the public IPv4 as the primary URL. Each alias
// redirects to it and receives a certificate only after its first use.
// Bicep cannot constrain array members, so the bootstrap validates every
// suffix before writing the derived names into config.yaml.
@description('DNS alias suffixes for the static public IPv4. Each alias certificate is requested only on first use. The direct-IP URL remains primary.')
param sslipDomains array = [
  'sslip.io'
]

@description('Deprecated single DNS alias suffix. When non-empty it replaces sslipDomains, preserving deployments that still pass the old parameter.')
param sslipDomain string = ''

var effectiveSslipDomains = !empty(sslipDomain) ? [sslipDomain] : sslipDomains

// Default false, where the AWS templates default their DebugSsh to true. Not
// caution for its own sake: on Lightsail, SSH is the only way to read
// /var/log/agent-box-bootstrap.log after a first boot that went wrong, so the
// port has to be open by default for the box to be debuggable at all. Azure
// has Run Command and VMAccess recovery through Azure RBAC with 22 shut.
// Serial-console login also needs a known local credential; reset the
// generated recovery password through VMAccess first. Leaving 22 open by
// default would also mean a portal user who picks authenticationType=password
// for convenience gets SSH password auth exposed to allowCidr, which defaults
// to the whole internet.
@description('Open port 22 to allowCidr. Off by default: Azure Run Command and VMAccess provide recovery through Azure RBAC with SSH closed. To enable SSH, supply your own recovery credential and restrict allowCidr first.')
param debugSsh bool = false

@description('Open inbound TCP 25 for optional email. Configure host email intake and STARTTLS separately; outbound SMTP restrictions remain in force.')
param emailIngress bool = false

@description('Linux user for SSH/serial-console debug access. NOT the agent user - the agent runs as userName.')
param adminUsername string = 'azureuser'

@description('Recovery account authentication. Leave password selected and adminPasswordOrKey empty to generate a separate recovery password. For your own SSH key, choose sshPublicKey and supply your public key. SSH stays closed unless debugSsh is enabled.')
@allowed([
  'sshPublicKey'
  'password'
])
param authenticationType string = 'password'

@description('Optional recovery credential. Leave empty for normal deployment; Azure generates a separate recovery password, so no SSH key or second password is needed. To use your own recovery credential, enter a password or SSH public key matching authenticationType. It is separate from webPassword and is not returned in outputs. Reset it through Azure if recovery access is needed.')
@secure()
param adminPasswordOrKey string = ''

@description('Prefix for every resource name in the group.')
@minLength(1)
@maxLength(40)
param namePrefix string = 'agent-box'

@description('Azure region. Defaults to the resource group\'s.')
param location string = resourceGroup().location

// ---------------------------------------------------------------------------

// Generate inside a nested deployment, where ARM evaluates the default itself.
// The portal only sees an empty optional field, never a newGuid expression it
// could submit literally as a predictable password. The module's output is
// secure and is consumed only by osProfile.adminPassword.
// An SSH public key passed without authenticationType (the old default) is
// still installed as a key: a key is far over the 72-character password limit.
var usePasswordAuth = authenticationType == 'password' && !startsWith(adminPasswordOrKey, 'ssh-')
var generateRecoveryPassword = usePasswordAuth && empty(adminPasswordOrKey)
module recoveryPassword 'recovery-password.bicep' = {
  name: '${namePrefix}-recovery-password'
}

var vmSize = split(vmSizeChoice, ' ')[0]

// The image SKU is looked up from an explicit map rather than sniffed out of
// the size string. Ampere sizes are spelled with a `p` in the family token
// (B2pls_v2) and x64 ones are not, but that is a naming convention, not a
// contract - and booting the arm64 image on an x64 size fails at allocation
// with nothing pointing at the cause. Adding a size to the picker above means
// adding its arch here, which is the point.
var imageSkuBySize = {
  Standard_B2pls_v2: 'server-arm64'
  Standard_B2ps_v2: 'server-arm64'
  Standard_B4pls_v2: 'server-arm64'
  Standard_B4ps_v2: 'server-arm64'
  Standard_B2als_v2: 'server'
}

// Both arms are spelled out rather than leaving the password one null, so the
// consequence of picking password auth is visible in the source instead of
// being inferred from an absent property: choosing it DOES enable SSH password
// authentication, to whatever allowCidr allows, whenever debugSsh is on.
var linuxConfiguration = usePasswordAuth ? {
  disablePasswordAuthentication: false
} : {
  disablePasswordAuthentication: true
  ssh: {
    publicKeys: [
      {
        path: '/home/${adminUsername}/.ssh/authorized_keys'
        keyData: adminPasswordOrKey
      }
    ]
  }
}

var sshRule = debugSsh ? [
  {
    name: 'ssh'
    properties: {
      priority: 1001
      protocol: 'Tcp'
      access: 'Allow'
      direction: 'Inbound'
      sourceAddressPrefix: allowCidr
      sourcePortRange: '*'
      destinationAddressPrefix: '*'
      destinationPortRange: '22'
    }
  }
] : []

// Port 80 is deliberately absent: Caddy is configured for TLS-ALPN-01 only, so
// nothing on the box ever answers there.
var httpsRule = {
  name: 'https'
  properties: {
    priority: 1000
    protocol: 'Tcp'
    access: 'Allow'
    direction: 'Inbound'
    sourceAddressPrefix: allowCidr
    sourcePortRange: '*'
    destinationAddressPrefix: '*'
    destinationPortRange: '443'
  }
}

var emailIngressRules = emailIngress ? [{
  name: 'email-ingress'
  properties: {
    priority: 1002
    protocol: 'Tcp'
    access: 'Allow'
    direction: 'Inbound'
    sourceAddressPrefix: '*'
    sourcePortRange: '*'
    destinationAddressPrefix: '*'
    destinationPortRange: '25'
  }
}] : []

// Raw SMTP outbound is the way a hijacked box gets used to send spam, and
// nothing this box legitimately runs needs it: mail through a real provider
// (SendGrid, SES, ...) goes out over authenticated submission on 587/465,
// which this rule leaves open. Explicit and low-numbered so it is evaluated
// ahead of the platform's own AllowInternetOutBound default rule (priority
// 65001), which would otherwise let it straight through.
var smtpEgressRule = {
  name: 'block-smtp-egress'
  properties: {
    priority: 100
    protocol: 'Tcp'
    access: 'Deny'
    direction: 'Outbound'
    sourceAddressPrefix: '*'
    sourcePortRange: '*'
    destinationAddressPrefix: 'Internet'
    destinationPortRange: '25'
  }
}

// Verbatim, because Bicep does not interpolate inside a multi-line string -
// which is exactly what we want for a shell script full of ${...}. Parameters
// go in through replace() below, the same way the Lightsail template seds its
// own placeholders. Keep this ASCII: it is base64'd into the template, read
// back by the extension handler, and the AWS/Azure CLIs have each been seen to
// mangle a non-ASCII byte on the way through (az vm create encodes
// --custom-data as latin-1 and dies on an em-dash).
var bootstrapTemplate = '''
#!/usr/bin/env bash
# agent-box native bootstrap, run once as root by the CustomScript extension.
#
# The handler decodes protectedSettings.script to a file and executes it, so
# the shebang above is honoured - but the guard below costs nothing and keeps
# the dialect independent of what any future handler does with it. The AWS
# twin of this script needs the guard for real: Lightsail PREPENDS its own
# "#!/bin/sh" preamble, which ran the whole thing under dash and killed every
# launch the old template ever had (issue #390).
if [ -z "${BASH_VERSION:-}" ]; then exec /bin/bash "$0" "$@"; fi
set -euxo pipefail
exec > >(tee /var/log/agent-box-bootstrap.log) 2>&1

# The extension handler runs with an almost empty environment - no HOME. Nix's
# own profile script dereferences $HOME unguarded (NIX_LINK=$HOME/.nix-profile),
# so sourcing it under `set -u` aborts the bootstrap with "HOME: unbound
# variable". Everything after this line wants a HOME too: `nix profile add`
# writes ~/.cache/nix, and the agent CLIs read ~/.config.
export HOME="${HOME:-/root}"
export DEBIAN_FRONTEND=noninteractive

# CustomScript can start while cloud-init is still running its own apt phase,
# and two apt-get runs fight over the dpkg lock. Wait it out, then still take
# the lock with a timeout rather than failing the deployment on a race.
cloud-init status --wait || true
APT="apt-get -o DPkg::Lock::Timeout=600 -qq"

# zram. Azure's linux-azure kernel splits the zram module into a separate
# linux-modules-extra package that the Ubuntu marketplace images do not
# install, so agent-box-zram.service fails on every Azure box and the box
# silently drops to disk swap alone (issue #435). This is the Azure-image half
# of that bug; whatever module-side fix #435 lands can drop these two lines.
# Non-fatal: a box without compressed swap is degraded, not broken - earlyoom
# still runs - and a kernel with no matching package must not fail the deploy.
#
# Guarded the same way the nix install below is: a compatible prebuilt image
# already installs this package for this exact kernel, since the image is a
# generalized snapshot of a VM that ran the same uname -r this script sees.
# Checking the module itself (rather than dpkg's database) is what the image actually
# provides; apt update is a network round trip this box does not owe on every
# boot when the answer is already yes (issue #697).
if modinfo zram >/dev/null 2>&1; then
  echo "zram module already present (image-provided); skipping apt"
else
  $APT update || true
  $APT install -y "linux-modules-extra-$(uname -r)" || \
    echo "WARNING: linux-modules-extra unavailable; zram will be missing (issue #435)"
fi

# Swap. There is no closure build on this path, but substituting the profile
# peaks high enough to be worth carrying, and the agent's own work leans on it.
if ! swapon --show=NAME --noheadings | grep -qx /agent-box-swap; then
  fallocate -l 2G /agent-box-swap || \
    dd if=/dev/zero of=/agent-box-swap bs=1M count=2048
  chmod 600 /agent-box-swap
  mkswap /agent-box-swap
  swapon /agent-box-swap
  echo '/agent-box-swap none swap sw 0 0' >> /etc/fstab
fi

# Nix as a package manager. Not NixOS: this box stays Ubuntu, so apt keeps
# owning the base OS (and unattended-upgrades keeps patching it).
# `agentbox apply` never calls apt.
#
# Guarded, because the installer REFUSES a host that already has /nix and
# exits non-zero - which under `set -e` takes the whole bootstrap, and with it
# the deployment, down with it. A stock marketplace image has no /nix and this
# is a plain install as before; a compatible prebuilt image already has nix
# and the runtime closure in its store (issue #697), and skipping straight to
# the profile below is the entire point of that image.
if [ -x /nix/var/nix/profiles/default/bin/nix ]; then
  echo "nix already present (image-provided); skipping the installer"
else
  curl -fsSL "@@NIXINSTALLER@@" | sh -s -- install linux --no-confirm --determinate
fi
# `set +u` around a script we do not own: the installer's profile snippet is
# free to reference whatever the next release wants, and it must not be able to
# abort the bootstrap.
set +u
. /nix/var/nix/profiles/default/etc/profile.d/nix-daemon.sh
set -u

# The runtime profile: payloads, tools, agent CLIs, shared assets. A system
# profile, so `nix profile rollback --profile ...` is the undo button and no
# user's own profile is touched. A Station image built for the exact runtime
# carries this profile already; skipping its re-resolution is intentional and
# is the fast path's whole point. Verify the executable instead of silently
# falling through to a slower mutable bootstrap if the wrong image was named.
AGENTBOX=/nix/var/nix/profiles/agent-box/bin/agentbox
if [ '@@IMAGERUNTIME@@' = true ]; then
  if [ ! -x "$AGENTBOX" ]; then
    echo "imageIncludesRuntime was set but the agent-box runtime profile is absent" >&2
    exit 1
  fi
  echo "using image-provided agent-box runtime"
else
  nix profile install \
    --profile /nix/var/nix/profiles/agent-box \
    "@@FLAKEREF@@#runtime"
fi

# The box's declared state. Everything host-specific the renderer needs, and
# nothing it has to rediscover for itself: ARM allocated the static public IP
# before it could attach the NIC and start this VM, and the same `host` value
# drives the deployment output. Supplying it explicitly keeps Caddy's
# certificate name and the displayed URL identical without spending first
# boot's old 60-second delay plus three 10-second stability checks asking an
# external check-IP service for an address Azure already gave us. No
# `sessions:` key - `agentbox apply`
# seeds none itself on a web-enabled box (issue #416/#468), landing first boot
# on the settings page instead of a started agent session. No opt-in back to
# the pre-#416 behaviour: a session seeded before the box's first sign-in
# cannot do anything anyway, since its agent CLI still has to authenticate
# first (issue #469). No `defaultAgent` either, for the same reason a
# deploy-time agent parameter was dropped (issue #552): which CLI to run is
# a choice the settings page's install+sign-in cards make per session, not
# one this box needs to have made for it before it ever boots. `agentbox`
# defaults to claude on its own. Current releases ignore `agents` and offer
# every harness (issue #1146); the list stays for older prebuilt runtimes.
install -d -m 0755 /etc/agent-box

# Bicep has no character constraint for a string parameter -- only length --
# so a raw portalIssuer/portalUser/sslipDomains value could close the single-quoted
# YAML scalar below, or worse, a newline plus the literal text
# "AGENTBOX_CONFIG" closes the heredoc itself and everything after runs
# as a shell command instead of landing in config.yaml (same class of bug
# base64(webPassword) above exists for, applied here because none of these
# three are secrets and so were substituted raw until now). Those values and
# Azure's public IP travel base64-encoded and are decoded and validated here.
# The user-supplied values use the same character classes the CFN twin's
# AllowedPattern enforces at the parameter itself -- Bicep has no such
# decorator, so the check has to happen at runtime instead. A bad value fails
# the boot rather than landing in config.yaml unvetted.
portal_issuer="$(printf %s '@@PORTALISSUERB64@@' | base64 -d)"
portal_redirect_url="$(printf %s '@@PORTALREDIRECTURLB64@@' | base64 -d)"
portal_user="$(printf %s '@@PORTALUSERIDB64@@' | base64 -d)"
if [ -n "$portal_issuer" ] || [ -n "$portal_user" ]; then
  if ! [[ "$portal_issuer" =~ ^https://[A-Za-z0-9._~:/?#@\!\&\(\)*+,\;=%-]+$ ]]; then
    echo "portalIssuer is not a plain https:// URL" >&2
    exit 1
  fi
  if ! [[ "$portal_user" =~ ^[A-Za-z0-9_.:@+-]{1,256}$ ]]; then
    echo "portalUser is not a plain account id" >&2
    exit 1
  fi
fi
if ! PORTAL_REDIRECT_URL="$portal_redirect_url" python3 - <<'PYURL'
import os
import re
import sys

value = os.environ["PORTAL_REDIRECT_URL"]
origin = r"https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?"
if value and not re.fullmatch(origin + r"(?:[/?#][-A-Za-z0-9._~:/?#@!$&()*+,;=%]*)?", value):
    sys.exit("portalRedirectUrl is not a plain HTTP(S) URL")
PYURL
then
  exit 1
fi
public_ip="$(printf %s '@@PUBLICIPB64@@' | base64 -d)"
if ! [[ "$public_ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
  echo "Azure public IP is not a plain IPv4 address" >&2
  exit 1
fi
# Decode the array as JSON, validate the same DNS-suffix grammar the runtime
# uses, reject duplicates, and emit a compact JSON array. JSON is valid YAML,
# so it can be inserted as one safely bounded scalar below.
if ! box_aliases="$(SSLIP_DOMAINS_JSON="$(printf %s '@@SSLIPDOMAINSB64@@' | base64 -d)" PUBLIC_IP="$public_ip" python3 - <<'PY'
import json
import os
import re
import sys

suffixes = json.loads(os.environ["SSLIP_DOMAINS_JSON"])
pattern = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
if not isinstance(suffixes, list) or not all(isinstance(value, str) for value in suffixes):
    sys.exit("sslipDomains must be an array of DNS suffix strings")
if len(suffixes) != len(set(suffixes)):
    sys.exit("sslipDomains must not contain duplicates")
if not all(pattern.fullmatch(value) for value in suffixes):
    sys.exit("sslipDomains entries must be DNS suffixes")
dashed = os.environ["PUBLIC_IP"].replace(".", "-")
aliases = [f"{dashed}.{suffix}" for suffix in suffixes]
if any(len(alias) > 253 for alias in aliases):
    sys.exit("sslipDomains entries make a hostname longer than 253 characters")
print(json.dumps(aliases, separators=(",", ":")))
PY
)"; then
  exit 1
fi

cat > /etc/agent-box/config.yaml <<'AGENTBOX_CONFIG'
domain: '@DOMAIN@'
agents: [claude, codex, agy]
web:
  enable: true
  aliases: @ALIASES@
  # Portal handover (issue #593). Empty is off, which is the module's own
  # default: a box deployed without the two portal parameters serves no
  # handover route and no unauthenticated endpoint. No key is configured --
  # the box fetches the portal's published key set from this issuer.
  portalIssuer: '@PORTALISSUER@'
  portalRedirectUrl: '@PORTALREDIRECTURL@'
users:
  @@USER@@:
    root: true
    portalUser: '@PORTALUSERID@'
AGENTBOX_CONFIG
# The validation above already rejected a backslash, but NOT '&' --
# portalIssuer's own class allows one, for a query string -- and sed's
# REPLACEMENT text treats '&' as "insert the match". Escape it (and a
# backslash, for good measure) before substituting into the heredoc just
# written, or an issuer URL containing one would splice the placeholder
# into config.yaml instead of the URL (same bug as the CFN twin, before its
# own fix). box_alias and public_ip already exclude both, but escaping
# them too costs nothing and keeps all substitutions uniform. box_aliases is
# already JSON made from validated DNS suffixes and the validated public IP.
esc_issuer=$(printf '%s' "$portal_issuer" | sed -e 's/[&\]/\\&/g')
esc_redirect=$(printf '%s' "$portal_redirect_url" | sed -e 's/[&\]/\\&/g')
esc_user=$(printf '%s' "$portal_user" | sed -e 's/[&\]/\\&/g')
esc_domain=$(printf '%s' "$public_ip" | sed -e 's/[&\]/\\&/g')
sed -i "s|@PORTALISSUER@|$esc_issuer|; s|@PORTALUSERID@|$esc_user|; s|@ALIASES@|$box_aliases|; s|@DOMAIN@|$esc_domain|" \
  /etc/agent-box/config.yaml
# Old prebuilt runtimes do not know this optional field. Keep their issuer
# fallback usable when no redirect was requested.
if [ -z "$portal_redirect_url" ]; then
  sed -i "/^  portalRedirectUrl:/d" /etc/agent-box/config.yaml
else
  # Last, and only in its own scalar: marker-like URL text stays literal.
  sed -i "/^  portalRedirectUrl:/s|@PORTALREDIRECTURL@|$esc_redirect|" /etc/agent-box/config.yaml
fi

# Extra standing instructions for the agent, if the deployment gave any.
install -d -m 0755 /etc/agent-box-guides
# base64, like every other free-text parameter: a quoted heredoc still ends at
# a line reading its own terminator, and a raw value could also carry a later
# marker (such as the web password's) into this file (issue #777).
printf %s '@@AGENTSMDB64@@' | base64 -d > /etc/agent-box-guides/AGENTS.stack.md

# Render and start everything. The password reaches the renderer through the
# environment and is hashed with argon2id, so it is never written to the box's
# disk in the clear.
#
# It arrives here BASE64-ENCODED, and that is load-bearing rather than tidy.
# Bicep has no pattern constraint for a parameter - only minLength/maxLength -
# so nothing can reject a password containing a single quote, and a raw
# substitution into the literal below would let one close the quote and run the
# rest of the password as root during first boot. Base64's alphabet is
# A-Za-z0-9+/= , so the encoded form cannot break out of any quoting.
#
# set +x for this one command: the trace this script runs under writes every
# expanded word to /var/log/agent-box-bootstrap.log, so leaving it on would put
# the password - encoded, which is not a secret-keeping measure - in a readable
# log on the box, which is precisely what "never written to disk" is supposed to
# mean. The extension also copies our stdout into
# /var/lib/waagent/custom-script/download/0/stdout.
set +x
AGENT_BOX_WEB_PASSWORD="$(printf %s '@@WEBPASSWORD@@' | base64 -d)" \
  "$AGENTBOX" apply --first-boot
set -x

# No signal step. This script's exit code is the deployment's: a failed apply
# exits non-zero above (set -e), the extension goes to Failed, and the ARM
# deployment fails instead of reporting a box that does not work.
echo "agent-box bootstrap complete"
'''

// Portal handover (issue #593): both or neither, since the module needs both
// before it serves anything.
var portalOn = !empty(portalUser) && !empty(portalIssuer)
// SCALARS only. The YAML lines live in the bootstrap template itself, so
// their indentation is visible to check_written_config -- injecting whole
// lines from here would put it somewhere no check could reach.
var portalUserYaml = portalOn ? portalUser : ''
var portalIssuerYaml = portalOn ? portalIssuer : ''

var bootstrap = replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(
  bootstrapTemplate,
  '@@NIXINSTALLER@@', nixInstallerUrl),
  '@@FLAKEREF@@', agentBoxFlakeRef),
  '@@USER@@', userName),
  // base64, not the plaintext: see the comment above the validation block,
  // and check_secrets() in scripts/check_azure_template.py, which fails if
  // this ever goes back to a raw substitution.
  '@@AGENTSMDB64@@', base64(agentsMd)),
  '@@SSLIPDOMAINSB64@@', base64(string(effectiveSslipDomains))),
  '@@WEBPASSWORD@@', base64(webPassword)),
  '@@PORTALISSUERB64@@', base64(portalIssuerYaml)),
  '@@PORTALREDIRECTURLB64@@', base64(portalRedirectUrl)),
  '@@PORTALUSERIDB64@@', base64(portalUserYaml)),
  // ARM string(true) renders `True`, while the shell branch deliberately
  // compares its marker to lowercase `true`.
  '@@IMAGERUNTIME@@', toLower(string(imageIncludesRuntime))),
  '@@PUBLICIPB64@@', base64(publicIp.properties.ipAddress))

// ---------------------------------------------------------------------------

// Static, so the IP URL and its certificate remain valid across a
// stop/start. A Standard-SKU public IP has no dynamic option anyway.
resource publicIp 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: '${namePrefix}-pip'
  location: location
  sku: {
    name: 'Standard'
  }
  properties: {
    publicIPAllocationMethod: 'Static'
    publicIPAddressVersion: 'IPv4'
  }
}

resource nsg 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: '${namePrefix}-nsg'
  location: location
  properties: {
    securityRules: concat([httpsRule, smtpEgressRule], sshRule, emailIngressRules)
  }
}

// 10.42.0.0/16 to match the AWS template's VPC, so the two deployments are
// diffable side by side.
resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: '${namePrefix}-vnet'
  location: location
  properties: {
    addressSpace: {
      addressPrefixes: [
        '10.42.0.0/16'
      ]
    }
    subnets: [
      {
        name: 'default'
        properties: {
          addressPrefix: '10.42.0.0/24'
          networkSecurityGroup: {
            id: nsg.id
          }
        }
      }
    ]
  }
}

resource nic 'Microsoft.Network/networkInterfaces@2024-05-01' = {
  name: '${namePrefix}-nic'
  location: location
  properties: {
    ipConfigurations: [
      {
        name: 'ipconfig1'
        properties: {
          subnet: {
            id: vnet.properties.subnets[0].id
          }
          privateIPAllocationMethod: 'Dynamic'
          publicIPAddress: {
            id: publicIp.id
          }
        }
      }
    ]
  }
}

resource vm 'Microsoft.Compute/virtualMachines@2024-07-01' = {
  name: '${namePrefix}-vm'
  location: location
  properties: {
    hardwareProfile: {
      vmSize: vmSize
    }
    storageProfile: {
      // An agent-box gallery image when one is named, the stock Canonical
      // marketplace image otherwise (issue #697). The image carries nix and
      // the runtime closure already realized in /nix/store, which is what
      // takes the bootstrap's dominant phase from ~3 minutes to seconds; the
      // bootstrap itself is identical either way and still installs the
      // profile from agentBoxFlakeRef, so an image that has fallen behind is
      // slower, never wrong.
      imageReference: empty(imageId) ? {
        publisher: 'Canonical'
        offer: 'ubuntu-24_04-lts'
        sku: imageSkuBySize[vmSize]
        version: 'latest'
      } : {
        id: imageId
      }
      osDisk: {
        createOption: 'FromImage'
        diskSizeGB: osDiskSizeGB
        managedDisk: {
          storageAccountType: 'StandardSSD_LRS'
        }
      }
    }
    osProfile: {
      computerName: namePrefix
      adminUsername: adminUsername
      adminPassword: usePasswordAuth ? (generateRecoveryPassword ? recoveryPassword.outputs.password : adminPasswordOrKey) : null
      linuxConfiguration: linuxConfiguration
    }
    networkProfile: {
      networkInterfaces: [
        {
          id: nic.id
        }
      ]
    }
    // Managed boot diagnostics, so the portal's serial console and boot
    // screenshot work without a storage account of our own. That is the only
    // way in if the bootstrap wedges before Caddy is up and SSH is closed.
    diagnosticsProfile: {
      bootDiagnostics: {
        enabled: true
      }
    }
  }
}

// The deployment's wait condition, and the only place the secrets live.
resource bootstrapExtension 'Microsoft.Compute/virtualMachines/extensions@2024-07-01' = {
  parent: vm
  name: 'agent-box-bootstrap'
  location: location
  properties: {
    publisher: 'Microsoft.Azure.Extensions'
    type: 'CustomScript'
    typeHandlerVersion: '2.1'
    autoUpgradeMinorVersion: true
    protectedSettings: {
      script: base64(bootstrap)
    }
  }
}

// ---------------------------------------------------------------------------

// The public IPv4 is primary. Each configured suffix creates a dashed-IP DNS
// alias; the dotted spelling is never included in an alias certificate.
var host = publicIp.properties.ipAddress
var aliasUrlValues = map(effectiveSslipDomains, suffix => 'https://${replace(host, '.', '-')}.${suffix}/${userName}/')

@description('Browser terminal. Sign in with the userName and the webPassword chosen at deployment time. The first load waits on Caddy\'s ACME certificate. (The URL deliberately carries no user@ prefix: Chrome answers the auth challenge with URL userinfo plus an EMPTY password, and credentials typed into the prompt cannot override the URL-embedded identity.)')
output webUrl string = 'https://${host}/${userName}/'

@description('DNS alias URLs. Caddy obtains each certificate on first use.')
output aliasUrls array = aliasUrlValues

@description('First DNS alias URL, retained for clients of the former single-value output. Empty when sslipDomains is empty.')
output sslipUrl string = length(aliasUrlValues) == 0 ? '' : aliasUrlValues[0]

@description('Claude Remote Control session name. Only meaningful if the session started from the settings page\'s install+sign-in cards is a claude one: after finishing `claude login` once in the browser terminal, the Claude desktop and mobile apps can drive it.')
output remoteControlSession string = '${userName}-main@${host}'

@description('Static public IPv4 address.')
output publicAddress string = publicIp.properties.ipAddress

@description('Debug access. Closed at the NSG unless debugSsh is true. Supply a known recovery credential for SSH, or use Azure Run Command/VMAccess with SSH closed.')
output sshCommand string = 'ssh ${adminUsername}@${publicIp.properties.ipAddress}'

@description('Where first-boot output lands if the deployment fails. The extension handler keeps its own copy of the same stream under /var/lib/waagent/custom-script/download/0/.')
output bootstrapLog string = '/var/log/agent-box-bootstrap.log'

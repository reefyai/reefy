################################################################################
#
# tailscale-reefy
#
# Pins the required Tailscale release independently of Buildroot's older recipe.
# Uses unmodified upstream Go source and Reefy's merged-/usr installation layout.
#
################################################################################

TAILSCALE_REEFY_VERSION = 1.106.3
TAILSCALE_REEFY_SITE = $(call github,tailscale,tailscale,v$(TAILSCALE_REEFY_VERSION))
TAILSCALE_REEFY_LICENSE = BSD-3-Clause
TAILSCALE_REEFY_LICENSE_FILES = LICENSE
TAILSCALE_REEFY_GOMOD = tailscale.com
TAILSCALE_REEFY_CPE_ID_VENDOR = tailscale
TAILSCALE_REEFY_BUILD_TARGETS = cmd/tailscale cmd/tailscaled
TAILSCALE_REEFY_LDFLAGS = \
	-X tailscale.com/version.longStamp=$(TAILSCALE_REEFY_VERSION) \
	-X tailscale.com/version.shortStamp=$(TAILSCALE_REEFY_VERSION)

define TAILSCALE_REEFY_INSTALL_INIT_SYSTEMD
	$(INSTALL) -D -m 0644 $(@D)/cmd/tailscaled/tailscaled.defaults \
		$(TARGET_DIR)/etc/default/tailscaled
	$(INSTALL) -D -m 0644 $(@D)/cmd/tailscaled/tailscaled.service \
		$(TARGET_DIR)/usr/lib/systemd/system/tailscaled.service
endef

# The merged-/usr installation needs no separate sbin symlink hook.

define TAILSCALE_REEFY_LINUX_CONFIG_FIXUPS
	$(call KCONFIG_ENABLE_OPT,CONFIG_IPV6)
	$(call KCONFIG_ENABLE_OPT,CONFIG_IPV6_MULTIPLE_TABLES)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NETFILTER)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NETFILTER_NETLINK)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NFT_CT)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NFT_MASQ)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NFT_NAT)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NF_CONNTRACK)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NF_NAT)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NF_TABLES)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NF_TABLES_INET)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NF_TABLES_IPV4)
	$(call KCONFIG_ENABLE_OPT,CONFIG_NF_TABLES_IPV6)
	$(call KCONFIG_ENABLE_OPT,CONFIG_TUN)
endef

$(eval $(golang-package))

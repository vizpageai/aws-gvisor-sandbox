#!/usr/bin/env python3
"""Replace legacy direct tenant internet egress with the trusted proxy path."""

from __future__ import annotations

import argparse

from kubernetes import client, config


def proxy_rule() -> client.V1NetworkPolicyEgressRule:
    return client.V1NetworkPolicyEgressRule(
        to=[
            client.V1NetworkPolicyPeer(
                namespace_selector=client.V1LabelSelector(
                    match_labels={"kubernetes.io/metadata.name": "default"}
                ),
                pod_selector=client.V1LabelSelector(match_labels={"app": "gvisor-egress-proxy"}),
            )
        ],
        ports=[client.V1NetworkPolicyPort(port=3128, protocol="TCP")],
    )


def is_legacy_public_rule(rule: client.V1NetworkPolicyEgressRule) -> bool:
    peers = rule.to or []
    ports = {int(port.port) for port in rule.ports or [] if str(port.port).isdigit()}
    return ports == {80, 443} and any(
        peer.ip_block is not None and peer.ip_block.cidr == "0.0.0.0/0" for peer in peers
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="apply changes; otherwise only report")
    args = parser.parse_args()
    config.load_kube_config()
    core = client.CoreV1Api()
    networking = client.NetworkingV1Api()
    namespaces = core.list_namespace(label_selector="gvisor-sandbox/tenant").items
    for namespace in namespaces:
        name = namespace.metadata.name
        policy = networking.read_namespaced_network_policy("tenant-default-isolation", name)
        rules = list(policy.spec.egress or [])
        replacements = sum(is_legacy_public_rule(rule) for rule in rules)
        if replacements != 1:
            raise RuntimeError(f"{name}: expected exactly one legacy public egress rule, found {replacements}")
        updated = [proxy_rule() if is_legacy_public_rule(rule) else rule for rule in rules]
        if args.apply:
            networking.patch_namespaced_network_policy(
                "tenant-default-isolation", name, {"spec": {"egress": updated}}
            )
        print(f"{name}: {'updated' if args.apply else 'would update'}")


if __name__ == "__main__":
    main()

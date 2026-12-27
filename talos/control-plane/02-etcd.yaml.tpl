# Talos 1.15 moved etcd out of v1alpha1 .cluster.etcd into its own documents
# (EtcdCAConfig, generated, and EtcdMemberConfig); both forms together are
# rejected ("etcd config is already set in v1alpha1 config").
apiVersion: v1alpha1
kind: EtcdMemberConfig
advertisedSubnets:
  - {{ .Data.lanSubnet }}
extraArgs:
  listen-metrics-urls: http://0.0.0.0:2381

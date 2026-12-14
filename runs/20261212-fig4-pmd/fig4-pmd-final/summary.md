| Backend | Batching | Antagonist | Last clean point (Mpps) | Median @0.2 / 1.0 / 2.0 Mpps (µs) | p99.9 @0.2 / 1.0 / 2.0 Mpps (µs) | Excluded points | Source |
|---|---|---|---|---|---|---|---|
| dpdk | n/a (polls) | none | 3.2 | 14 / 15 / 16 | 144 / 189 / 201 | 0 | 20261211-205408-fig4-pmd |
| dpdk | n/a (polls) | streamdram | 3.2 | 17 / 18 / 20 | 181 / 203 / 211 | 0 | 20261211-235746-fig4-redo-b |
| afxdp-zc-bpf | default | none | 3.0 | 27 / 45 / 51 | 180 / 232 / 257 | 1 | 20261211-232345-fig4-redo-a |
| afxdp-zc-bpf | default | streamdram | 2.6 | 31 / 49 / 53 | 210 / 241 / 272 | 2 | 20261211-232345-fig4-redo-a |
| afxdp-zc | default | none | 2.8 | 27 / 41 / 54 | 192 / 223 / 262 | 1 | 20261211-205408-fig4-pmd |
| afxdp-zc | default | streamdram | 2.0 | 31 / 46 / 57 | 206 / 241 / 287 | 1 | 20261211-205408-fig4-pmd |
| afxdp-copy | default | none | 0.8 | 41 / – / – | 201 / – / – | 0 | 20261211-205408-fig4-pmd |
| afxdp-copy | default | streamdram | 0.6 | 50 / – / – | 243 / – / – | 1 | 20261211-205408-fig4-pmd |
| dpdk-afxdp-pmd-zc | default | none | 2.0 | 27 / 41 / 58 | 178 / 229 / 417 | 2 | 20261211-205408-fig4-pmd |
| dpdk-afxdp-pmd-zc | default | streamdram | 1.8 | 31 / 45 / – | 209 / 244 / – | 2 | 20261211-235746-fig4-redo-b |
| dpdk-afxdp-pmd-copy | default | none | 0.6 | 41 / – / – | 195 / – / – | 0 | 20261211-205408-fig4-pmd |
| dpdk-afxdp-pmd-copy | default | streamdram | 0.6 | 49 / – / – | 239 / – / – | 0 | 20261211-205408-fig4-pmd |
| dpdk-afpacket | default | none | 0.6 | 208 / – / – | 466 / – / – | 0 | 20261212-002102-fig4-redo-c |
| dpdk-afpacket | default | streamdram | 0.4 | 228 / – / – | 453 / – / – | 1 | 20261211-205408-fig4-pmd |

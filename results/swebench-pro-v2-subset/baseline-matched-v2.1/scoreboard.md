# SWE-Bench Pro V2 · matched-v2.1 protocol; 12-task predetermined subset; not an official SWE-Bench score

| Arm | Passed / matched completed | Overall passed / scheduled | HARD-51 passed / scheduled | Standard passed / scheduled | Harness failure attempts |
| --- | --- | --- | --- | --- | --- |
| Qwen4 | 9 / 12 | 9 / 12 | 5 / 6 | 4 / 6 | 0 |
| Opus 4.8 | 10 / 12 | 10 / 12 | 6 / 6 | 4 / 6 | 2 |

## Paired outcomes

| both_pass | qwen_only | opus_only | both_fail | pending |
| --- | --- | --- | --- | --- |
| 9 | 0 | 1 | 2 | 0 |

## Task results

| Task | Cohort | Pair outcome | Arm | Harness failure attempts | Resolved | Failure class | Stop reason | Turns | Prompt tokens | Completion tokens | Reasoning tokens | Agent wall (s) | Grade wall (s) | Qwen decode tok/s | Budget exhaustion | Length continuations | Tool calls |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| instance_NodeBB__NodeBB-8168c6c40707478f71b8af60300830fe554c778c-vf2cf3cbd463b7ad942381f1c6d077626485a1e9e | HARD-51 | both_pass | Qwen4 | 0 | yes | none | model_finished | 32 | 882966 | 19611 | 12119 | 385.693 | 37.85 | 91.214 | no | 0 | apply_edit × 7, grep_repo × 6, read_file × 11, run_cmd × 22 |
| instance_NodeBB__NodeBB-8168c6c40707478f71b8af60300830fe554c778c-vf2cf3cbd463b7ad942381f1c6d077626485a1e9e | HARD-51 | both_pass | Opus 4.8 | 0 | yes | none | model_finished | 42 | 2260719 | 31193 | — | 564.12 | 35.7 | — | no | 0 | apply_edit × 11, grep_repo × 11, read_file × 24, run_cmd × 3 |
| instance_ansible__ansible-40ade1f84b8bb10a63576b0ac320c13f57c87d34-v6382ea168a93d80a64aab1fbd8c4f02dc5ada5bf | HARD-51 | opus_only | Qwen4 | 0 | no | budget_exhausted | context_limit | 36 | 3050400 | 96919 | 77456 | 1283.069 | 124.513 | 85.812 | no | 0 | apply_edit × 2, grep_repo × 7, list_files × 3, read_file × 10, run_cmd × 26 |
| instance_ansible__ansible-40ade1f84b8bb10a63576b0ac320c13f57c87d34-v6382ea168a93d80a64aab1fbd8c4f02dc5ada5bf | HARD-51 | opus_only | Opus 4.8 | 2 | yes | none | model_finished | 39 | 2219842 | 77405 | — | 953.829 | 77.847 | — | no | 0 | apply_edit × 4, grep_repo × 6, list_files × 1, read_file × 4, run_cmd × 26 |
| instance_element-hq__element-web-5dfde12c1c1c0b6e48f17e3405468593e39d9492-vnan | HARD-51 | both_pass | Qwen4 | 0 | yes | none | model_finished | 87 | 3904935 | 38699 | 28674 | 1918.302 | 51.697 | 84.942 | no | 0 | apply_edit × 16, grep_repo × 1, list_files × 1, read_file × 2, run_cmd × 75 |
| instance_element-hq__element-web-5dfde12c1c1c0b6e48f17e3405468593e39d9492-vnan | HARD-51 | both_pass | Opus 4.8 | 0 | yes | none | model_finished | 38 | 917669 | 12074 | — | 215.404 | 69.181 | — | no | 0 | apply_edit × 10, grep_repo × 2, read_file × 14, run_cmd × 12 |
| instance_flipt-io__flipt-2ca5dfb3513e4e786d2b037075617cccc286d5c3 | HARD-51 | both_pass | Qwen4 | 0 | yes | none | max_turns | 100 | 6126295 | 49112 | 29539 | 1242.174 | 245.594 | 84.456 | no | 0 | apply_edit × 13, grep_repo × 10, list_files × 3, read_file × 17, run_cmd × 72 |
| instance_flipt-io__flipt-2ca5dfb3513e4e786d2b037075617cccc286d5c3 | HARD-51 | both_pass | Opus 4.8 | 0 | yes | none | max_turns | 100 | 5785461 | 45360 | — | 1304.486 | 240.782 | — | no | 0 | apply_edit × 11, grep_repo × 13, list_files × 1, read_file × 22, run_cmd × 55 |
| instance_future-architect__vuls-5af1a227339e46c7abf3f2815e4c636a0c01098e | HARD-51 | both_pass | Qwen4 | 0 | yes | none | model_finished | 26 | 547764 | 14673 | 7572 | 917.521 | 465.138 | 98.827 | no | 0 | apply_edit × 5, grep_repo × 3, read_file × 5, run_cmd × 16 |
| instance_future-architect__vuls-5af1a227339e46c7abf3f2815e4c636a0c01098e | HARD-51 | both_pass | Opus 4.8 | 0 | yes | none | model_finished | 25 | 468703 | 12421 | — | 974.573 | 532.856 | — | no | 0 | apply_edit × 4, grep_repo × 7, list_files × 1, read_file × 9, run_cmd × 4 |
| instance_gravitational__teleport-1316e6728a3ee2fc124e2ea0cc6a02044c87a144-v626ec2a48416b10a88641359a169d99e935ff037 | HARD-51 | both_pass | Qwen4 | 0 | yes | none | model_finished | 37 | 1055578 | 18793 | 9004 | 520.503 | 53.724 | 94.596 | no | 0 | apply_edit × 14, grep_repo × 7, list_files × 3, read_file × 7, run_cmd × 14 |
| instance_gravitational__teleport-1316e6728a3ee2fc124e2ea0cc6a02044c87a144-v626ec2a48416b10a88641359a169d99e935ff037 | HARD-51 | both_pass | Opus 4.8 | 0 | yes | none | model_finished | 21 | 435381 | 16017 | — | 306.011 | 50.48 | — | no | 0 | apply_edit × 10, read_file × 5, run_cmd × 5 |
| instance_internetarchive__openlibrary-00bec1e7c8f3272c469a58e1377df03f955ed478-v13642507b4fc1f8d234172bf8129942da2c2ca26 | Standard | both_pass | Qwen4 | 0 | yes | none | model_finished | 9 | 33520 | 2657 | 796 | 50.152 | 13.619 | 106.232 | no | 0 | apply_edit × 1, grep_repo × 3, list_files × 1, read_file × 2, run_cmd × 3 |
| instance_internetarchive__openlibrary-00bec1e7c8f3272c469a58e1377df03f955ed478-v13642507b4fc1f8d234172bf8129942da2c2ca26 | Standard | both_pass | Opus 4.8 | 0 | yes | none | model_finished | 7 | 31762 | 2056 | — | 41.282 | 19.577 | — | no | 0 | apply_edit × 1, grep_repo × 2, read_file × 2, run_cmd × 1 |
| instance_navidrome__navidrome-0130c6dc13438b48cf0fdfab08a89e357b5517c9 | Standard | both_pass | Qwen4 | 0 | yes | none | model_finished | 48 | 1120403 | 10701 | 5371 | 409.541 | 47.454 | 89.144 | no | 0 | apply_edit × 14, grep_repo × 16, list_files × 3, read_file × 15, run_cmd × 14 |
| instance_navidrome__navidrome-0130c6dc13438b48cf0fdfab08a89e357b5517c9 | Standard | both_pass | Opus 4.8 | 0 | yes | none | model_finished | 35 | 736740 | 10448 | — | 326.286 | 49.357 | — | no | 0 | apply_edit × 12, grep_repo × 6, list_files × 1, read_file × 10, run_cmd × 8 |
| instance_protonmail__webclients-01b519cd49e6a24d9a05d2eb97f54e420740072e | Standard | both_pass | Qwen4 | 0 | yes | none | model_finished | 30 | 491945 | 14257 | 9409 | 406.141 | 88.989 | 88.885 | no | 0 | apply_edit × 9, grep_repo × 5, read_file × 3, run_cmd × 25 |
| instance_protonmail__webclients-01b519cd49e6a24d9a05d2eb97f54e420740072e | Standard | both_pass | Opus 4.8 | 0 | yes | none | model_finished | 20 | 204459 | 5725 | — | 197.687 | 95.038 | — | no | 0 | apply_edit × 7, grep_repo × 5, list_files × 2, read_file × 7, run_cmd × 4 |
| instance_qutebrowser__qutebrowser-01d1d1494411380d97cac14614a829d3a69cecaf-v2ef375ac784985212b1805e1d0431dc8f1b3c171 | Standard | both_pass | Qwen4 | 0 | yes | none | model_finished | 81 | 4152272 | 36179 | 24736 | 750.945 | 16.904 | 88.552 | no | 0 | apply_edit × 12, grep_repo × 1, read_file × 7, run_cmd × 68 |
| instance_qutebrowser__qutebrowser-01d1d1494411380d97cac14614a829d3a69cecaf-v2ef375ac784985212b1805e1d0431dc8f1b3c171 | Standard | both_pass | Opus 4.8 | 0 | yes | none | model_finished | 57 | 1476245 | 16152 | — | 398.156 | 19.206 | — | no | 0 | apply_edit × 7, grep_repo × 5, list_files × 3, read_file × 7, run_cmd × 35 |
| instance_tutao__tutanota-51818218c6ae33de00cbea3a4d30daac8c34142e-vc4e41fd0029957297843cb9dec4a25c7c756f029 | Standard | both_fail | Qwen4 | 0 | no | model_failure | model_finished | 59 | 2128183 | 24893 | 16031 | 624.036 | 86.907 | 87.557 | no | 0 | apply_edit × 10, grep_repo × 3, read_file × 12, run_cmd × 37 |
| instance_tutao__tutanota-51818218c6ae33de00cbea3a4d30daac8c34142e-vc4e41fd0029957297843cb9dec4a25c7c756f029 | Standard | both_fail | Opus 4.8 | 0 | no | model_failure | model_finished | 25 | 740419 | 21650 | — | 453.889 | 89.748 | — | no | 0 | apply_edit × 5, grep_repo × 6, read_file × 14, run_cmd × 2 |
| instance_NodeBB__NodeBB-00c70ce7b0541cfc94afe567921d7668cdc8f4ac-vnan | Standard | both_fail | Qwen4 | 0 | no | model_failure | model_finished | 49 | 935068 | 12096 | 6505 | 260.624 | 340.817 | 86.404 | no | 0 | apply_edit × 10, grep_repo × 21, list_files × 2, read_file × 13, run_cmd × 17 |
| instance_NodeBB__NodeBB-00c70ce7b0541cfc94afe567921d7668cdc8f4ac-vnan | Standard | both_fail | Opus 4.8 | 0 | no | model_failure | model_finished | 33 | 509320 | 12317 | — | 234.373 | 327.3 | — | no | — | — |

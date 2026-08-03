# Evidence-anchored property-graph induction

Use this corpus algorithm as an independent alternative to embedding-cluster/slot-tree pipelines. Do not import or call `astar.*`.

## 1. Atomic observation frame

Convert each report into independently auditable frames:

```yaml
raw_span: "left renal pelvis measures 8 mm"
section: findings
anatomy_path: [abdomen, urinary_system, kidney]
concept: renal_pelvis
facet: anteroposterior_diameter
value_type: quantity
normalized_value: 8
unit: mm
polarity: present
uncertainty: certain
temporality: current
laterality: left
trigger_concept: ""
```

Preserve `report_id` and character or sentence locator. The frame is not yet a template field.

## 2. Canonical signatures and aliases

Ask the selected LLM to normalize labels locally while preserving anatomy, facet, value type, laterality semantics, and scope. After all local batches finish, send every distinct local result through one global consolidation pass. Require exactly one global mapping per candidate and fail on missing, duplicate, or internally inconsistent mappings. Form a signature:

```text
(section, anatomy_path, merge_group, value_type)
```

Merge only identical signatures. A `merge_group` denotes one interchangeable database field and must resolve to one canonical concept/facet inside an anatomy path. Store surface forms as aliases. Never merge merely because embeddings or labels are similar.

Normalization is a bounded LLM decision. Local models receive distinct raw signatures; the global model receives all batch-normalized candidates. Code, not the model, verifies complete global coverage and forms the final tuple. Global missing mappings do not fall back to identity.

## 3. Report transactions and property graph

Treat each report as a transaction of canonical signatures. Build:

- field nodes with report support, observation count, value distribution, aliases, and anatomy path;
- containment edges from anatomy paths;
- co-occurrence edges with joint support;
- directed association candidates with confidence and lift;
- optional evidence-anchor edges to authoritative claims.

## 4. Field selection by compression and stability

For each candidate field `f`, compare representing its observations literally with representing them through a reusable field plus encoded values:

```text
MDL_gain(f) = literal_bits(f) - template_bits(f)
```

Estimate literal bits from normalized span token length. Estimate template bits from field-header cost, alias residuals, value entropy, and presence bitmap cost. Retain a corpus candidate only when:

- report support reaches the configured minimum;
- MDL gain is positive;
- bootstrap stability reaches the configured threshold.

Rare authoritative guideline fields may remain clinical core through the evidence channel; corpus rarity cannot remove them.

The implementation uses a transparent character-length proxy for literal encoding and Shannon entropy for presence/value encoding. It stores both costs and the gain for inspection. The exact estimator is an ablation parameter, not a claim that the proxy is an optimal compressor.

## 5. Conditional-module candidates

For retained fields `A` and `B`, compute:

```text
confidence(A→B) = support(A∩B) / support(A)
lift(A→B) = confidence(A→B) / support(B)
```

Propose `B` as conditionally activated by `A` only when joint count, confidence, lift, and semantic compatibility pass thresholds. Mark the rule inferred and require review; association is not clinical causality.

## 6. Deterministic tree compilation

Build the tree from normalized section and anatomy paths, then concept, then facet. LLMs may normalize names but do not choose an unconstrained global tree. Stable IDs derive from the normalized path. Conflicting value types remain separate candidates or enter the conflict log.

The leaf ID contains value type as the last component, so a quantity and a categorical statement cannot collide even when their concept and facet labels match.

## 7. Exact span-to-template trace

For every retained leaf, keep the following chain:

```text
report_id + locator + raw_span
  -> observation_id
  -> raw signature
  -> normalization mapping + reason
  -> canonical signature
  -> field-node statistics (support, entropy, MDL, stability)
  -> stable template field ID
  -> corpus evidence claim
```

Example:

```text
"Left renal pelvis AP diameter 8 mm"
  -> (findings, [abdomen, kidney], renal_pelvis, ap_diameter, quantity)
  -> support=0.31, MDL_gain=1840 bits, stability=0.91
  -> corpus.findings.abdomen.kidney.renal_pelvis.ap_diameter.quantity
```

The LLM performs semantic parsing and alias normalization only. Python performs grouping, counts, entropy, bootstrap sampling, association tests, ID construction, schema compilation, and validation. Thus changing the LLM changes observable mappings but not the decision formula.

Pseudocode:

```text
O = union(extract_observations(report) for report in corpus)
M = normalize(distinct(raw_signature(o) for o in O))
O' = apply_complete_mapping_or_identity(O, M)
G = group O' by exact canonical_signature
for node in G:
    calculate report_support, value_entropy, MDL_gain, bootstrap_stability
    retain only if all configured gates pass
E = association_edges(retained_nodes, min_joint, min_confidence, min_lift)
T = deterministic_tree(retained_nodes, section/anatomy/concept/facet/value_type)
validate(render(T))
```

## 8. Evidence/corpus fusion

- Evidence-supported nodes may become `clinical_core` according to authority rules.
- Corpus-only retained nodes remain `research_extension` until independently supported.
- Evidence-only nodes remain in the template even if absent from the sample corpus.
- Corpus observations supply aliases, empirical coverage, and conditional hypotheses, not clinical authority.

## 9. Ablation surfaces

Log provider, model, prompt version, response hash, random seed, thresholds, and corpus hash. Expose independent routes for search planning, evidence extraction, observation extraction, and concept normalization. Useful ablations include no LLM query expansion, no corpus channel, no MDL filter, no stability filter, no evidence anchors, and alternative models per task.

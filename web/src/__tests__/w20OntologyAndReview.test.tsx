import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  COMMON_REASON_CODES,
  HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS,
  REASON_CODE_LABELS,
  ReviewQueueTab,
  getBlockedHighRiskReason,
  getItemBlockedHighRiskReason,
} from "../components/workbench/ReviewQueueTab";
import { PortalProvider } from "../state/PortalContext";
import {
  CONDITION_DIRECTION_LABELS,
  EXTENDED_PROPERTY_CATEGORY_ORDER,
  EXTENDED_PROPERTY_LABELS,
  EXTENDED_PROPERTY_VOCABULARY,
} from "../utils/ontology";

const READY_PAYLOAD = {
  status: "ready",
  postgres_ok: true,
  index_ok: true,
  retrieval_backend: "milvus",
  documents_ready: 1,
  active_blocks: 10,
  searchable_properties: 5,
  outbox_pending: 0,
  detail: null,
};

const OVERVIEW_PAYLOAD = {
  scope_tag: "public",
  profile: "stress100",
  db_name: "polymer_kb_v2",
  collection_name: "polymer_knowledge_chunks",
  capabilities: {
    mcp_http_enabled: true,
    mcp_endpoint: "/mcp",
    openai_compat_enabled: false,
    auth_mode: "api_key",
  },
  counts: {
    documents_ready: 1,
    documents_total: 1,
    grades_total: 1,
    active_blocks: 10,
    searchable_properties: 5,
    open_reviews: 4,
    outbox_pending: 0,
  },
  family_distribution: [],
  doc_type_distribution: [],
  polymer_families: ["PA66"],
  property_vocabulary: EXTENDED_PROPERTY_VOCABULARY,
};

function jsonRes(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const EXPECTED_BASELINE_26_ORDER = [
  "density",
  "water_absorption_24h",
  "mold_shrinkage",
  "tensile_strength",
  "tensile_modulus",
  "elongation_at_break",
  "flexural_strength",
  "flexural_modulus",
  "notched_impact_kj_m2",
  "notched_impact_j_m",
  "hdt",
  "glass_transition_temp",
  "melting_temp",
  "cte",
  "volume_resistivity",
  "dielectric_constant",
  "flexural_strain",
  "compressive_strength",
  "vicat_softening_temp",
  "melt_flow_rate",
  "limiting_oxygen_index",
  "glow_wire_ignition_temp",
  "glow_wire_flammability_index",
  "comparative_tracking_index",
  "dissipation_factor",
  "ul94_rating",
];

const EXPECTED_W20_TAIL_7 = [
  {
    property_name_std: "unnotched_impact_kj_m2",
    label: "简支梁/悬臂梁无缺口冲击强度 (kJ/m²)",
    si_unit: "kJ/m2",
    category: "Mechanical",
  },
  {
    property_name_std: "unnotched_impact_j_m",
    label: "悬臂梁无缺口冲击强度 (J/m)",
    si_unit: "J/m",
    category: "Mechanical",
  },
  {
    property_name_std: "shore_hardness_d",
    label: "邵氏 D 硬度",
    si_unit: "Shore D",
    category: "Mechanical",
  },
  {
    property_name_std: "shore_hardness_a",
    label: "邵氏 A 硬度",
    si_unit: "Shore A",
    category: "Mechanical",
  },
  {
    property_name_std: "surface_resistivity",
    label: "表面电阻率",
    si_unit: "Ohm/sq",
    category: "Electrical",
  },
  {
    property_name_std: "dielectric_strength",
    label: "介电强度 / 击穿强度",
    si_unit: "kV/mm",
    category: "Electrical",
  },
  {
    property_name_std: "thermal_conductivity",
    label: "导热系数",
    si_unit: "W/(m*K)",
    category: "Thermal",
  },
];

const EXPECTED_BLOCKED_27 = [
  "grade_header_mismatch",
  "grade_header_contradiction",
  "unresolved_grade",
  "unnotched_impact_mismatch",
  "notched_impact_mismatch",
  "reverse_notched_impact_mismatch",
  "no_break_qualitative",
  "loi_out_of_bounds",
  "processing_temp_as_melting_temp",
  "amorphous_polymer_melting_temp",
  "saturated_water_absorption_as_24h",
  "invalid_interval",
  "out_of_physical_bounds",
  "unsupported_unit",
  "unknown_property",
  "unit_mismatch_with_source",
  "cell_value_mismatch",
  "value_role_header_contradiction",
  "property_value_conflict",
  "condition_state_header_mismatch",
  "condition_direction_mismatch",
  "unrelated_footnote_leak",
  "cte_scale_missing",
  "missing_mandatory_condition",
  "unsupported_enum",
  "invalid_condition_state",
  "plus_minus_unsupported",
];

describe("Wave 20 Slice 4: 33 commercial ontology & single-item 27-code review guard", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.restoreAllMocks();
  });

  it("expands ontology vocabulary 26 -> 33 strictly at tail and adds IN_PLANE/THROUGH_PLANE labels", () => {
    expect(EXTENDED_PROPERTY_VOCABULARY).toHaveLength(33);

    // Baseline 26 items preserved in exact order
    const baselineSlice = EXTENDED_PROPERTY_VOCABULARY.slice(0, 26).map(
      (item) => item.property_name_std,
    );
    expect(baselineSlice).toEqual(EXPECTED_BASELINE_26_ORDER);

    // Tail 7 commercial properties strictly match contract
    const tailSlice = EXTENDED_PROPERTY_VOCABULARY.slice(26);
    expect(tailSlice).toHaveLength(7);
    for (let i = 0; i < EXPECTED_W20_TAIL_7.length; i += 1) {
      const expected = EXPECTED_W20_TAIL_7[i];
      const actual = tailSlice[i];
      expect(actual.property_name_std).toBe(expected.property_name_std);
      expect(actual.si_unit).toBe(expected.si_unit);
      expect(actual.category).toBe(expected.category);
      expect(actual.is_enum).toBe(false);
      expect(actual.enum_values).toEqual([]);
      expect(EXTENDED_PROPERTY_LABELS[expected.property_name_std]).toBe(expected.label);
    }

    // Category ordering covers all 33 unique properties
    const orderedKeys = EXTENDED_PROPERTY_CATEGORY_ORDER.flatMap((c) => c.propertyOrder);
    expect(orderedKeys).toHaveLength(33);
    expect(new Set(orderedKeys).size).toBe(33);
    for (const item of EXTENDED_PROPERTY_VOCABULARY) {
      expect(orderedKeys).toContain(item.property_name_std);
    }

    // Thermal direction labels
    expect(CONDITION_DIRECTION_LABELS.IN_PLANE).toBe("面内 (In-Plane)");
    expect(CONDITION_DIRECTION_LABELS.THROUGH_PLANE).toBe("穿透/法向 (Through-Plane)");
  });

  it("maintains 1:1 coverage across all 27 high-risk blocked reason codes", () => {
    expect(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.size).toBe(27);
    expect(Array.from(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS).sort()).toEqual(
      [...EXPECTED_BLOCKED_27].sort(),
    );

    for (const code of EXPECTED_BLOCKED_27) {
      expect(HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.has(code)).toBe(true);
      expect(COMMON_REASON_CODES).toContain(code);
      expect(typeof REASON_CODE_LABELS[code]).toBe("string");
      expect(REASON_CODE_LABELS[code].length).toBeGreaterThan(0);
      expect(getBlockedHighRiskReason(code)).toBe(code);
      expect(getBlockedHighRiskReason(`low_confidence, ${code}`)).toBe(code);
    }

    expect(REASON_CODE_LABELS.notched_impact_mismatch).toBe(
      "缺口冲击不可混入无缺口冲击体系",
    );
    expect(REASON_CODE_LABELS.reverse_notched_impact_mismatch).toBe(
      "反向缺口冲击不可混入缺口/无缺口体系",
    );
    expect(REASON_CODE_LABELS.no_break_qualitative).toBe(
      "无断裂 (NB/No Break) 属定性结果，须人工确认或标定",
    );
  });

  it("disables single-item approve and defaults to edit_approve for high-risk items while keeping low-risk approve usable", async () => {
    const decisionCalls: Array<{ reviewId: number; body: Record<string, unknown> }> = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/oidc-config")) return jsonRes({ enabled: false });
      if (url.includes("/api/v1/auth/me")) {
        return jsonRes({
          authenticated: true,
          auth_mode: "api_key",
          caller_id: "rev@example.com",
          role: "reviewer",
          allowed_scopes: ["public"],
          auth_method: "api_key",
          can_write: true,
          can_admin: false,
        });
      }
      if (url.includes("/api/v1/review/queue")) {
        return jsonRes({
          scope_tag: "public",
          status: "open",
          total: 4,
          limit: 20,
          offset: 0,
          items: [
            {
              review_id: 201,
              prop_id: "p-rev-notch",
              block_id: "blk-201",
              doc_id: "doc-201",
              file_name: "tds_impact.pdf",
              scope_tag: "public",
              reason_code: "reverse_notched_impact_mismatch",
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: "2026-12-29T00:00:00Z",
              resolved_at: null,
              grade_id: "g1",
              canonical_grade: "PA66-REV",
              property_name_std: "unnotched_impact_kj_m2",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "65",
              raw_unit: "kJ/m^2",
              value_role: "typical",
              condition_state: "dry",
              conflict_group_id: null,
              si_lower: 65,
              si_upper: 65,
            },
            {
              review_id: 202,
              prop_id: "p-nb",
              block_id: "blk-202",
              doc_id: "doc-201",
              file_name: "tds_impact.pdf",
              scope_tag: "public",
              reason_code: "no_break_qualitative",
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: "2026-12-29T00:00:00Z",
              resolved_at: null,
              grade_id: "g2",
              canonical_grade: "PEEK-450G",
              property_name_std: "unnotched_impact_kj_m2",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "NB",
              raw_unit: "kJ/m^2",
              value_role: "typical",
              condition_state: "dry",
              conflict_group_id: null,
              si_lower: null,
              si_upper: null,
            },
            {
              review_id: 203,
              prop_id: "p-low-risk",
              block_id: "blk-203",
              doc_id: "doc-201",
              file_name: "tds_tc.pdf",
              scope_tag: "public",
              reason_code: "low_confidence",
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: "2026-12-29T00:00:00Z",
              resolved_at: null,
              grade_id: "g3",
              canonical_grade: "PPS-TC",
              property_name_std: "thermal_conductivity",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "3.5",
              raw_unit: "W/(m*K)",
              value_role: "typical",
              condition_state: "dry",
              condition_direction: "IN_PLANE",
              conflict_group_id: null,
              si_lower: 3.5,
              si_upper: 3.5,
            },
            {
              review_id: 204,
              prop_id: null,
              block_id: "blk-204",
              doc_id: "doc-201",
              file_name: "draft.md",
              scope_tag: "public",
              reason_code: "report_draft_pending",
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: "2026-12-29T00:00:00Z",
              resolved_at: null,
              grade_id: null,
              canonical_grade: null,
              property_name_std: null,
              review_status: null,
              trust_level: null,
              raw_value_str: null,
              raw_unit: null,
              value_role: null,
              condition_state: null,
              conflict_group_id: null,
              si_lower: null,
              si_upper: null,
            },
          ],
        });
      }
      const match = url.match(/\/api\/v1\/review\/(\d+)\/decision/);
      if (match) {
        const reviewId = Number(match[1]);
        const body = JSON.parse(String(init?.body ?? "{}"));
        decisionCalls.push({ reviewId, body });
        return jsonRes({
          review_id: reviewId,
          action: body.action,
          prop_id: "p-low-risk",
          review_status: "approved",
          trust_level: "expert_verified",
          conflict_group_id: null,
          outbox_seq_ids: [],
          rechecked_singleton_ids: [],
          restored_auto_approved_ids: [],
          demoted_pending_ids: [],
          secondary_conflict_groups: [],
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <ReviewQueueTab />
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByText("PA66-REV")).toBeInTheDocument();
    expect(screen.getByText("方向：面内 (In-Plane)")).toBeInTheDocument();

    // High-risk items #201 & #202: default edit_approve, approve option disabled with hint
    for (const id of [201, 202]) {
      const sel = screen.getByLabelText("裁决动作", {
        selector: `#rv-action-${id}`,
      }) as HTMLSelectElement;
      expect(sel.value).toBe("edit_approve");
      const approveOpt = sel.querySelector('option[value="approve"]') as HTMLOptionElement;
      expect(approveOpt.disabled).toBe(true);
      expect(approveOpt.textContent).toBe("直接通过（高风险已禁用，请改用修正通过或驳回）");
    }

    // No-prop item #204 keeps dismiss default
    const sel204 = screen.getByLabelText("裁决动作", {
      selector: "#rv-action-204",
    }) as HTMLSelectElement;
    expect(sel204.value).toBe("dismiss");

    // Low-risk item #203: default approve, enabled, submits cleanly
    const sel203 = screen.getByLabelText("裁决动作", {
      selector: "#rv-action-203",
    }) as HTMLSelectElement;
    expect(sel203.value).toBe("approve");
    const approveOpt203 = sel203.querySelector('option[value="approve"]') as HTMLOptionElement;
    expect(approveOpt203.disabled).toBe(false);

    const card203 = sel203.closest("article")!;
    const submitBtn203 = card203.querySelector("button.btn-primary") as HTMLButtonElement;
    fireEvent.click(submitBtn203);

    await waitFor(() => {
      expect(decisionCalls).toHaveLength(1);
      expect(decisionCalls[0].reviewId).toBe(203);
      expect(decisionCalls[0].body.action).toBe("approve");
    });
  });

  it("prefers server-computed blocked_high_risk_reason over reason_code and renders 409 error_envelope message", async () => {
    expect(
      getItemBlockedHighRiskReason({
        reason_code: "low_confidence",
        blocked_high_risk_reason: "unit_mismatch_with_source",
      }),
    ).toBe("unit_mismatch_with_source");
    expect(
      getItemBlockedHighRiskReason({
        reason_code: "notched_impact_mismatch",
        blocked_high_risk_reason: null,
      }),
    ).toBe("notched_impact_mismatch");

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/oidc-config")) return jsonRes({ enabled: false });
      if (url.includes("/api/v1/auth/me")) {
        return jsonRes({
          authenticated: true,
          auth_mode: "api_key",
          caller_id: "rev@example.com",
          role: "reviewer",
          allowed_scopes: ["public"],
          auth_method: "api_key",
          can_write: true,
          can_admin: false,
        });
      }
      if (url.includes("/api/v1/review/queue")) {
        return jsonRes({
          scope_tag: "public",
          status: "open",
          total: 2,
          limit: 20,
          offset: 0,
          items: [
            {
              review_id: 301,
              prop_id: "p-verifier-only",
              block_id: "blk-301",
              doc_id: "doc-301",
              file_name: "tds_hidden.pdf",
              scope_tag: "public",
              reason_code: "low_confidence",
              blocked_high_risk_reason: "unit_mismatch_with_source",
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: "2026-12-29T00:00:00Z",
              resolved_at: null,
              grade_id: "g1",
              canonical_grade: "PA66-HIDDEN",
              property_name_std: "unnotched_impact_kj_m2",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "60",
              raw_unit: "kJ/m2",
              value_role: "typical",
              condition_state: "dry",
              conflict_group_id: null,
              si_lower: 60,
              si_upper: 60,
            },
            {
              review_id: 302,
              prop_id: "p-409-env",
              block_id: "blk-302",
              doc_id: "doc-301",
              file_name: "tds_409.pdf",
              scope_tag: "public",
              reason_code: "low_confidence",
              blocked_high_risk_reason: null,
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: "2026-12-29T00:00:00Z",
              resolved_at: null,
              grade_id: "g2",
              canonical_grade: "PA66-409",
              property_name_std: "tensile_strength",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "180",
              raw_unit: "MPa",
              value_role: "typical",
              condition_state: "dry",
              conflict_group_id: null,
              si_lower: 180,
              si_upper: 180,
            },
          ],
        });
      }
      if (url.includes("/api/v1/review/302/decision")) {
        return jsonRes(
          {
            detail: "high_risk_requires_manual_edit",
            error: {
              code: "HIGH_RISK_REQUIRES_MANUAL_EDIT",
              message: "高风险阻断码 notched_impact_mismatch 禁止直接 approve",
              request_id: "req_409_env",
            },
          },
          409,
        );
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <ReviewQueueTab />
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByText("PA66-HIDDEN")).toBeInTheDocument();
    const sel301 = screen.getByLabelText("裁决动作", {
      selector: "#rv-action-301",
    }) as HTMLSelectElement;
    expect(sel301.value).toBe("edit_approve");
    expect(sel301.querySelector('option[value="approve"]')).toBeDisabled();
    expect(screen.getByText("高风险 · 需手工修订审批")).toBeInTheDocument();

    // Selecting #301 marks it blocked in batch stats
    fireEvent.click(screen.getByLabelText("选择审核条目 #301"));
    expect(screen.getByRole("button", { name: "批量批准 (0)" })).toBeDisabled();

    // Submitting #302 triggers 409 error_envelope and surfaces error.message clearly
    const sel302 = screen.getByLabelText("裁决动作", {
      selector: "#rv-action-302",
    }) as HTMLSelectElement;
    const submitBtn302 = sel302.closest("article")!.querySelector("button.btn-primary") as HTMLButtonElement;
    fireEvent.click(submitBtn302);
    expect(
      await screen.findByText(/高风险阻断码 notched_impact_mismatch 禁止直接 approve/),
    ).toBeInTheDocument();
  });
});

import type { BinRecord, MessageRecord, SessionRecord } from "@/types/chat";

export const mockBins: BinRecord[] = [
  {
    user_id: "00000000-0000-0000-0000-000000000001",
    can_edit: true,
    can_manage: true,
    id: "11111111-1111-1111-1111-111111111111",
    title: "Policy Bin",
    description: "HR and compliance documents",
    vector_namespace: "ns-policy",
  },
  {
    user_id: "00000000-0000-0000-0000-000000000001",
    can_edit: true,
    can_manage: true,
    id: "22222222-2222-2222-2222-222222222222",
    title: "Engineering Bin",
    description: "Architecture notes and runbooks",
    vector_namespace: "ns-engineering",
  },
  {
    user_id: "00000000-0000-0000-0000-000000000001",
    can_edit: true,
    can_manage: true,
    id: "33333333-3333-3333-3333-333333333333",
    title: "Product Bin",
    description: "Roadmap, PRDs, and release notes",
    vector_namespace: "ns-product",
  },
];

const mockSessionA = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
const mockSessionB = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb";

export const mockSessions: SessionRecord[] = [
  {
    id: mockSessionA,
    user_id: "00000000-0000-0000-0000-000000000001",
    title: "Policy Q&A",
    initial_bin_ids: [mockBins[0].id],
    last_active_bin_ids: [mockBins[0].id, mockBins[1].id],
    created_at: "2026-10-20T09:00:00Z",
    updated_at: "2026-10-20T09:15:00Z",
  },
  {
    id: mockSessionB,
    user_id: "00000000-0000-0000-0000-000000000001",
    title: "Product handoff prep",
    initial_bin_ids: [mockBins[2].id],
    last_active_bin_ids: [mockBins[2].id],
    created_at: "2026-10-21T14:00:00Z",
    updated_at: "2026-10-21T14:10:00Z",
  },
];

export const mockMessagesBySession: Record<string, MessageRecord[]> = {
  [mockSessionA]: [
    {
      id: "m-user-1",
      session_id: mockSessionA,
      user_id: "00000000-0000-0000-0000-000000000001",
      role: "user",
      content: "What obligations are listed in the policy?",
      bin_ids_used: [mockBins[0].id],
      retrieval_mode: null,
      citations: [],
      provider_metadata: {},
      prompt_versions: {},
    },
    {
      id: "m-assistant-1",
      session_id: mockSessionA,
      user_id: "00000000-0000-0000-0000-000000000001",
      role: "assistant",
      content:
        "The policy requires annual review, notice delivery within 30 days, and explicit renewal confirmation.",
      bin_ids_used: [mockBins[0].id],
      retrieval_mode: "grounded",
      citations: [
        {
          item_name: "policy_v3.pdf",
          chunk_excerpt:
            "Section 3 states annual review and 30-day notice requirements.",
          bin_title: "Policy Bin",
          chunk_id: "policy_chunk_1",
          score: 0.94,
        },
      ],
      provider_metadata: {},
      prompt_versions: { answer_generator: "v1" },
    },
  ],
  [mockSessionB]: [
    {
      id: "m-user-2",
      session_id: mockSessionB,
      user_id: "00000000-0000-0000-0000-000000000001",
      role: "user",
      content: "Draft a short launch update.",
      bin_ids_used: [],
      retrieval_mode: null,
      citations: [],
      provider_metadata: {},
      prompt_versions: {},
    },
    {
      id: "m-assistant-2",
      session_id: mockSessionB,
      user_id: "00000000-0000-0000-0000-000000000001",
      role: "assistant",
      content:
        "Launch update: rollout is on schedule, QA completed, and onboarding docs are ready.",
      bin_ids_used: [],
      retrieval_mode: "parametric",
      citations: [],
      provider_metadata: {},
      prompt_versions: { answer_generator_parametric: "v1" },
    },
  ],
};

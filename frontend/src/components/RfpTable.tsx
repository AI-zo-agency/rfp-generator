"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { motion } from "motion/react";
import {
  alignGoNoGoRecommendation,
  computeOverallGoScore,
  daysUntil,
  formatDate,
} from "@/lib/format";
import { expoOutEase } from "@/lib/motion";
import type { ProposalDraftSummary } from "@/lib/proposal-draft-progress";
import { describeRfpIntake } from "@/lib/rfp-intake";
import {
  formatGoNoGoBadgeLabel,
  getWorkflowStepDisplay,
  hasGeneratedProposal,
  isGoNoGoScoringBlocked,
  isGoNoGoUnscored,
  isNewIntake,
  isProposalInProgress,
  needsGoNoGoDecision,
} from "@/lib/rfp-process";
import type { RfpRecord } from "@/types/rfp";
import { DeleteRfpButton } from "./DeleteRfpButton";
import { GoNoGoBadge } from "./StatusBadge";
import { GoSign } from "./GoSign";
import { OutlineTabs } from "./ui/OutlineTabs";
import {
  IconCalendar,
  IconCheck,
  IconClock,
  IconTrash,
} from "./ui/icons";

type FilterTab =
  | "all"
  | "go"
  | "pending"
  | "in_progress"
  | "new"
  | "awaiting_packet"
  | "overdue"
  | "score_gt_3";

/** Header chips above workflow tabs — not part of OutlineTabs. */
type DueSoonMode = "off" | "all" | "has_proposal" | "no_proposal";

const DUE_SOON_DAYS = 14;

const filterTabs: { id: FilterTab; label: string }[] = [
  { id: "all", label: "All" },
  { id: "go", label: "Go RFPs" },
  { id: "pending", label: "Needs Decision" },
  { id: "in_progress", label: "Drafting" },
  { id: "new", label: "New Intake" },
  { id: "awaiting_packet", label: "Awaiting packet" },
  { id: "overdue", label: "Overdue" },
  { id: "score_gt_3", label: "Score > 3" },
];

const dueSoonChips: {
  id: Exclude<DueSoonMode, "off">;
  label: string;
  icon: "none" | "check" | "clock";
}[] = [
  { id: "all", label: "All due", icon: "none" },
  { id: "has_proposal", label: "Created", icon: "check" },
  { id: "no_proposal", label: "Pending", icon: "clock" },
];

const rowVariants = {
  hidden: { opacity: 0, y: 6 },
  visible: {
    opacity: 1,
    y: 0,
    transition: { duration: 0.32, ease: expoOutEase },
  },
};

function rfpGoScore(rfp: RfpRecord): number | null {
  return computeOverallGoScore(
    rfp.fitScore,
    rfp.worthScore,
    rfp.goNoGoAnalysis?.decisionMatrix
  );
}

function calendarDaysUntil(dateStr: string): number {
  return Math.ceil(
    (new Date(dateStr).getTime() - Date.now()) / (1000 * 60 * 60 * 24)
  );
}

function isOverdueRfp(rfp: RfpRecord): boolean {
  if (!rfp.dueDate) return false;
  return daysUntil(rfp.dueDate).label === "Overdue";
}

/** Due today through DUE_SOON_DAYS ahead — excludes overdue and undated. */
function isDueSoonRfp(rfp: RfpRecord): boolean {
  if (!rfp.dueDate) return false;
  const days = calendarDaysUntil(rfp.dueDate);
  return days >= 0 && days <= DUE_SOON_DAYS;
}

function sortBySoonestDue(rfps: RfpRecord[]): RfpRecord[] {
  return [...rfps].sort((a, b) => {
    const da = a.dueDate ? new Date(a.dueDate).getTime() : Number.POSITIVE_INFINITY;
    const db = b.dueDate ? new Date(b.dueDate).getTime() : Number.POSITIVE_INFINITY;
    return da - db;
  });
}

function hasScoreGreaterThan3(rfp: RfpRecord): boolean {
  const score = rfpGoScore(rfp);
  return score !== null && score > 3;
}

function filterRfps(rfps: RfpRecord[], tab: FilterTab): RfpRecord[] {
  switch (tab) {
    case "go":
      return rfps.filter((r) => r.goNoGo === "go");
    case "pending":
      return rfps.filter(needsGoNoGoDecision);
    case "in_progress":
      return rfps.filter(isProposalInProgress);
    case "new":
      return rfps.filter(isNewIntake);
    case "awaiting_packet":
      return rfps.filter(isGoNoGoScoringBlocked);
    case "overdue":
      return rfps.filter(isOverdueRfp);
    case "score_gt_3":
      return rfps.filter(hasScoreGreaterThan3);
    default:
      return rfps;
  }
}

function applyDueSoonFilter(
  rfps: RfpRecord[],
  mode: DueSoonMode,
  hasProposal: (rfp: RfpRecord) => boolean
): RfpRecord[] {
  if (mode === "off") return rfps;
  // Rolling window: due today through +DUE_SOON_DAYS from "today" (recomputes each load).
  const dueSoon = rfps.filter(isDueSoonRfp);
  if (mode === "has_proposal") {
    return sortBySoonestDue(dueSoon.filter(hasProposal));
  }
  if (mode === "no_proposal") {
    return sortBySoonestDue(dueSoon.filter((r) => !hasProposal(r)));
  }
  return sortBySoonestDue(dueSoon);
}

/** Single status chip for Fit-blocked / unscored rows — keep score column free of the same phrase. */
function AwaitingPacketBadge({ rfp }: { rfp: RfpRecord }) {
  return (
    <span
      className="inline-flex items-center rounded-full border border-amber-200/80 bg-amber-50 px-2.5 py-1 text-[11px] font-bold tracking-wide text-amber-900"
      title="Fit already checked this upload. Score appears after the full RFP is attached and Fit is re-run."
    >
      {formatGoNoGoBadgeLabel(rfp)}
    </span>
  );
}

function RfpIntakeLine({
  rfp,
  stacked = false,
}: {
  rfp: RfpRecord;
  stacked?: boolean;
}) {
  const intake = describeRfpIntake(rfp);

  if (stacked) {
    return (
      <div
        className="text-[11px] leading-snug text-zo-text-muted"
        title={intake.tooltip}
      >
        <p className="font-semibold text-zo-text-secondary">{intake.method}</p>
        <p className="mt-1">
          {intake.syncedLabel}
          {intake.justwinDateLabel ? (
            <>
              <span className="mx-1.5 text-zo-border">·</span>
              <span className="font-medium text-zo-text-secondary">
                {intake.justwinDateLabel}
              </span>
            </>
          ) : null}
        </p>
      </div>
    );
  }

  return (
    <p
      className="mt-1.5 text-[11px] leading-snug text-zo-text-muted"
      title={intake.tooltip}
    >
      <span className="font-semibold text-zo-text-secondary">{intake.method}</span>
      <span className="mx-1.5 text-zo-border">·</span>
      <span>{intake.syncedLabel}</span>
      {intake.justwinDateLabel ? (
        <>
          <span className="mx-1.5 text-zo-border">·</span>
          <span className="font-medium text-zo-text-secondary">
            {intake.justwinDateLabel}
          </span>
        </>
      ) : null}
    </p>
  );
}

function RfpRowMeta({ rfp }: { rfp: RfpRecord }) {
  const goScore = rfpGoScore(rfp);
  const scale5 = goScore !== null && goScore <= 5;
  const displayGoNoGo = alignGoNoGoRecommendation(rfp.goNoGo, goScore);

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs text-zo-text-muted">
          {rfp.sector} · {rfp.location}
        </span>
      </div>
      <div className="lg:hidden">
        <RfpIntakeLine rfp={rfp} />
      </div>
      {rfp.pdfUrl ? (
        <a
          href={rfp.pdfUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="mt-2 inline-flex items-center gap-1.5 text-xs font-semibold text-zo-teal hover:text-zo-orange"
        >
          View PDF →
        </a>
      ) : null}
      <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-zo-text-muted lg:hidden">
        <span>
          <span className="font-semibold text-foreground">Client:</span>{" "}
          {rfp.client}
        </span>
        <span>
          <span className="font-semibold text-foreground">Due:</span>{" "}
          {formatDate(rfp.dueDate)}
        </span>
      </div>
      <div className="mt-3 flex flex-wrap items-center gap-2 lg:hidden">
        {isGoNoGoUnscored(rfp) ? (
          <AwaitingPacketBadge rfp={rfp} />
        ) : displayGoNoGo === "go" ? (
          <GoSign />
        ) : (
          <GoNoGoBadge recommendation={displayGoNoGo} />
        )}
        {goScore !== null ? (
          <span className="text-xs font-semibold text-zo-text-secondary">
            Score {scale5 ? `${goScore}/5` : goScore}
          </span>
        ) : null}
      </div>
    </>
  );
}

interface RfpTableProps {
  rfps: RfpRecord[];
  showFilters?: boolean;
}

function matchesSearch(rfp: RfpRecord, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  return (
    rfp.title.toLowerCase().includes(q) ||
    rfp.client.toLowerCase().includes(q) ||
    rfp.location.toLowerCase().includes(q) ||
    rfp.sector.toLowerCase().includes(q) ||
    (rfp.description || "").toLowerCase().includes(q)
  );
}

export function RfpTable({ rfps, showFilters = true }: RfpTableProps) {
  const router = useRouter();
  const [activeFilter, setActiveFilter] = useState<FilterTab>("all");
  const [dueSoonMode, setDueSoonMode] = useState<DueSoonMode>("off");
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [bulkDeleting, setBulkDeleting] = useState(false);
  const [bulkError, setBulkError] = useState<string | null>(null);
  const [bulkConfirmOpen, setBulkConfirmOpen] = useState(false);
  const [bulkMode, setBulkMode] = useState<"selection" | "overdue_no_proposal">(
    "selection"
  );
  const [draftFilledByRfpId, setDraftFilledByRfpId] = useState<Set<string>>(
    () => new Set()
  );

  useEffect(() => {
    let cancelled = false;
    async function loadDrafts() {
      try {
        const res = await fetch("/api/rfps/proposal-draft-summaries", {
          cache: "no-store",
        });
        if (!res.ok || cancelled) return;
        const body = (await res.json()) as {
          summaries?: ProposalDraftSummary[];
        };
        const next = new Set<string>();
        for (const row of body.summaries ?? []) {
          if (!row?.rfpId) continue;
          if ((row.filledCount ?? 0) > 0) next.add(row.rfpId);
        }
        if (!cancelled) setDraftFilledByRfpId(next);
      } catch {
        // Keep stage/googleDoc heuristics if summaries are unavailable.
      }
    }
    void loadDrafts();
    return () => {
      cancelled = true;
    };
  }, []);

  const rfpHasCreatedProposal = useMemo(() => {
    return (rfp: RfpRecord) => {
      if (hasGeneratedProposal(rfp)) return true;
      if (draftFilledByRfpId.has(rfp.id)) return true;
      if (rfp.externalId && draftFilledByRfpId.has(rfp.externalId)) return true;
      if (
        rfp.externalId &&
        draftFilledByRfpId.has(`rfp-jw-${rfp.externalId}`)
      ) {
        return true;
      }
      return false;
    };
  }, [draftFilledByRfpId]);

  const filtered = useMemo(() => {
    const byTab = filterRfps(rfps, activeFilter);
    const byDueSoon = applyDueSoonFilter(
      byTab,
      dueSoonMode,
      rfpHasCreatedProposal
    );
    return byDueSoon.filter((r) => matchesSearch(r, searchQuery));
  }, [rfps, activeFilter, dueSoonMode, searchQuery, rfpHasCreatedProposal]);

  const overdueRfps = useMemo(() => rfps.filter(isOverdueRfp), [rfps]);
  const overdueWithProposal = useMemo(
    () => overdueRfps.filter(rfpHasCreatedProposal),
    [overdueRfps, rfpHasCreatedProposal]
  );
  const overdueWithoutProposal = useMemo(
    () => overdueRfps.filter((r) => !rfpHasCreatedProposal(r)),
    [overdueRfps, rfpHasCreatedProposal]
  );

  const dueSoonBase = useMemo(
    () =>
      rfps
        .filter(isDueSoonRfp)
        .filter((r) => matchesSearch(r, searchQuery)),
    [rfps, searchQuery]
  );
  const dueSoonCounts = useMemo(
    () => ({
      all: dueSoonBase.length,
      has_proposal: dueSoonBase.filter(rfpHasCreatedProposal).length,
      no_proposal: dueSoonBase.filter((r) => !rfpHasCreatedProposal(r)).length,
    }),
    [dueSoonBase, rfpHasCreatedProposal]
  );

  const tabsWithCounts = filterTabs.map((tab) => ({
    ...tab,
    count: applyDueSoonFilter(
      filterRfps(rfps, tab.id),
      dueSoonMode,
      rfpHasCreatedProposal
    ).filter((r) => matchesSearch(r, searchQuery)).length,
  }));

  const allFilteredSelected =
    filtered.length > 0 && filtered.every((r) => selectedIds.has(r.id));
  const selectedInView = filtered.filter((r) => selectedIds.has(r.id));
  const bulkTargets =
    bulkMode === "overdue_no_proposal"
      ? overdueWithoutProposal.filter((r) => selectedIds.has(r.id))
      : selectedInView;
  const deletingOverdueWithoutProposal =
    bulkMode === "overdue_no_proposal" && bulkTargets.length > 0;

  function toggleOne(id: string) {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function toggleAllFiltered() {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (allFilteredSelected) {
        for (const r of filtered) next.delete(r.id);
      } else {
        for (const r of filtered) next.add(r.id);
      }
      return next;
    });
  }

  function openDeleteAllOverdue() {
    if (overdueWithoutProposal.length === 0) return;
    setBulkMode("overdue_no_proposal");
    setSelectedIds(new Set(overdueWithoutProposal.map((r) => r.id)));
    setBulkError(null);
    setBulkConfirmOpen(true);
  }

  function openBulkDeleteSelection() {
    if (selectedInView.length === 0) return;
    setBulkMode("selection");
    setBulkConfirmOpen(true);
  }

  function changeFilter(id: FilterTab) {
    setActiveFilter(id);
    setSelectedIds(new Set());
    setBulkError(null);
    setBulkMode("selection");
  }

  function changeDueSoonMode(mode: Exclude<DueSoonMode, "off">) {
    setDueSoonMode((prev) => (prev === mode ? "off" : mode));
    setSelectedIds(new Set());
    setBulkError(null);
    setBulkMode("selection");
  }

  async function handleBulkDelete() {
    const ids = bulkTargets.map((r) => r.id);
    if (ids.length === 0) return;
    setBulkDeleting(true);
    setBulkError(null);
    const failed: string[] = [];
    for (const id of ids) {
      try {
        const response = await fetch(`/api/rfps/${id}`, { method: "DELETE" });
        if (!response.ok) {
          failed.push(id);
        }
      } catch {
        failed.push(id);
      }
    }
    setBulkDeleting(false);
    setBulkConfirmOpen(false);
    setBulkMode("selection");
    if (failed.length > 0) {
      setBulkError(
        `Deleted ${ids.length - failed.length} of ${ids.length}. ${failed.length} failed.`
      );
      setSelectedIds(new Set(failed));
    } else {
      setSelectedIds(new Set());
    }
    router.refresh();
  }

  const bulkModal =
    bulkConfirmOpen && typeof document !== "undefined"
      ? createPortal(
          <div
            className="fixed inset-0 z-[200] flex items-center justify-center p-4 sm:p-6"
            role="dialog"
            aria-modal="true"
            aria-labelledby="bulk-delete-rfp-title"
          >
            <button
              type="button"
              className="absolute inset-0 bg-slate-900/20 backdrop-blur-[2px]"
              aria-label="Close bulk delete confirmation"
              onClick={() => {
                if (bulkDeleting) return;
                setBulkConfirmOpen(false);
                setBulkMode("selection");
              }}
            />
            <div className="relative z-10 w-full max-w-md rounded-2xl border border-zo-border bg-white p-6 shadow-[0_24px_64px_rgba(15,23,42,0.12)]">
              <h2
                id="bulk-delete-rfp-title"
                className="font-heading text-lg font-bold text-foreground"
              >
                {deletingOverdueWithoutProposal
                  ? `Delete ${bulkTargets.length} overdue RFP${
                      bulkTargets.length === 1 ? "" : "s"
                    } without proposals?`
                  : `Delete ${bulkTargets.length} RFP${
                      bulkTargets.length === 1 ? "" : "s"
                    }?`}
              </h2>
              <p className="mt-2 text-sm leading-relaxed text-zo-text-secondary">
                {deletingOverdueWithoutProposal ? (
                  <>
                    Only past-due RFPs that never got a proposal draft will be
                    removed (with their PDFs). This cannot be undone.
                  </>
                ) : (
                  "Selected opportunities under the current filter will be removed with their proposal drafts and PDFs. This cannot be undone."
                )}
              </p>
              {deletingOverdueWithoutProposal &&
              overdueWithProposal.length > 0 ? (
                <div className="mt-3 rounded-lg border border-zo-border bg-zo-surface-muted/60 px-3 py-2.5 text-xs text-zo-text-secondary">
                  <p className="font-semibold text-foreground">
                    Keeping {overdueWithProposal.length} overdue with a
                    proposal
                  </p>
                  <ul className="mt-1.5 list-disc pl-4">
                    {overdueWithProposal.slice(0, 8).map((r) => (
                      <li key={r.id} className="truncate">
                        {r.title}
                        <span className="text-zo-text-muted">
                          {" "}
                          · {r.stage.replace(/_/g, " ")}
                          {r.dueDate ? ` · due ${formatDate(r.dueDate)}` : ""}
                        </span>
                      </li>
                    ))}
                    {overdueWithProposal.length > 8 ? (
                      <li>…and {overdueWithProposal.length - 8} more</li>
                    ) : null}
                  </ul>
                </div>
              ) : null}
              <ul className="mt-3 max-h-40 list-disc overflow-y-auto pl-5 text-xs text-zo-text-muted">
                {bulkTargets.slice(0, 12).map((r) => (
                  <li key={r.id} className="truncate">
                    {r.title}
                  </li>
                ))}
                {bulkTargets.length > 12 ? (
                  <li>…and {bulkTargets.length - 12} more</li>
                ) : null}
              </ul>
              <div className="mt-6 flex flex-wrap justify-end gap-2">
                <button
                  type="button"
                  onClick={() => {
                    setBulkConfirmOpen(false);
                    setBulkMode("selection");
                  }}
                  disabled={bulkDeleting}
                  className="zo-btn secondary !py-2.5 disabled:opacity-50"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => void handleBulkDelete()}
                  disabled={bulkDeleting}
                  className="zo-btn !border-zo-danger !bg-zo-danger !py-2.5 hover:!bg-red-700 disabled:opacity-50"
                >
                  {bulkDeleting
                    ? "Deleting…"
                    : deletingOverdueWithoutProposal
                      ? `Delete ${bulkTargets.length} without proposals`
                      : `Delete ${bulkTargets.length}`}
                </button>
              </div>
            </div>
          </div>,
          document.body
        )
      : null;

  return (
    <section className="zo-card overflow-hidden">
      <div className="flex flex-col gap-4 border-b border-zo-border px-4 py-5 sm:px-6 sm:py-6 lg:px-8">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="font-heading text-xl font-bold text-foreground">
              Active RFPs
            </h2>
            <p className="mt-1 text-sm text-zo-text-muted">
              {rfps.length} opportunities in pipeline
              {searchQuery.trim()
                ? ` · ${filtered.length} match${filtered.length === 1 ? "" : "es"}`
                : ""}
            </p>
          </div>
          {overdueWithoutProposal.length > 0 || selectedInView.length > 0 ? (
            <div className="flex flex-wrap items-center gap-2">
              {overdueWithoutProposal.length > 0 ? (
                <button
                  type="button"
                  onClick={openDeleteAllOverdue}
                  disabled={bulkDeleting}
                  className="zo-btn secondary inline-flex items-center gap-2 !border-zo-danger/40 !py-2 !text-xs text-zo-danger hover:!border-zo-danger hover:!bg-zo-danger/8 disabled:opacity-60"
                  title={
                    overdueWithProposal.length > 0
                      ? `Keeps ${overdueWithProposal.length} overdue with proposals`
                      : undefined
                  }
                >
                  <IconTrash className="h-3.5 w-3.5" />
                  Delete overdue without proposals (
                  {overdueWithoutProposal.length})
                </button>
              ) : null}
              {selectedInView.length > 0 ? (
                <>
                  <span className="text-xs font-semibold text-zo-text-secondary">
                    {selectedInView.length} selected
                  </span>
                  <button
                    type="button"
                    onClick={openBulkDeleteSelection}
                    disabled={bulkDeleting}
                    className="zo-btn secondary inline-flex items-center gap-2 !border-zo-danger/40 !py-2 !text-xs text-zo-danger hover:!border-zo-danger hover:!bg-zo-danger/8 disabled:opacity-60"
                  >
                    <IconTrash className="h-3.5 w-3.5" />
                    Bulk delete
                  </button>
                </>
              ) : null}
            </div>
          ) : null}
        </div>

        <div className="flex flex-col gap-3 xl:flex-row xl:items-stretch xl:gap-3">
          <div className="relative w-full xl:max-w-sm xl:shrink-0">
            <svg
              className="pointer-events-none absolute left-3 top-1/2 z-[1] h-4 w-4 -translate-y-1/2 text-zo-text-muted"
              fill="none"
              viewBox="0 0 24 24"
              stroke="currentColor"
              strokeWidth={2}
              aria-hidden
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                d="M21 21l-5.197-5.197m0 0A7.5 7.5 0 105.196 5.196a7.5 7.5 0 0010.607 10.607z"
              />
            </svg>
            <input
              type="search"
              value={searchQuery}
              onChange={(e) => {
                setSearchQuery(e.target.value);
                setSelectedIds(new Set());
                setBulkError(null);
              }}
              placeholder="Search RFPs by title, client, location…"
              className="zo-input h-full min-h-11 w-full rounded-xl py-2.5 pl-10 pr-3 text-sm outline-none transition-smooth focus:border-zo-orange focus:ring-2 focus:ring-zo-orange/10 [&::-webkit-search-cancel-button]:hidden"
              aria-label="Search RFPs"
            />
          </div>

          {showFilters ? (
            <div className="flex min-w-0 flex-1 flex-col gap-2 rounded-2xl border border-zo-orange/25 bg-white px-3 py-2.5 shadow-sm sm:flex-row sm:items-center sm:gap-3">
              <div className="flex min-w-0 shrink-0 items-center gap-2.5">
                <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-zo-orange/10">
                  <IconCalendar
                    className="h-4 w-4 text-zo-orange"
                    aria-hidden
                  />
                </span>
                <div className="min-w-0">
                  <p className="text-sm font-bold leading-tight text-foreground">
                    Upcoming Deadlines
                  </p>
                  <p className="text-[11px] leading-tight text-zo-text-muted">
                    Due within {DUE_SOON_DAYS} days of today
                  </p>
                </div>
              </div>

              <div
                className="hidden h-8 w-px shrink-0 bg-zo-border sm:block"
                aria-hidden
              />

              <div className="min-w-[9rem] shrink-0 sm:w-36">
                <p className="text-xs font-bold leading-tight text-foreground">
                  <span className="tabular-nums">
                    {dueSoonCounts.has_proposal}
                  </span>
                  {" of "}
                  <span className="tabular-nums">{dueSoonCounts.all}</span>
                  {" created"}
                </p>
                <div
                  className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-[#e8ebe9]"
                  role="progressbar"
                  aria-valuemin={0}
                  aria-valuemax={dueSoonCounts.all}
                  aria-valuenow={dueSoonCounts.has_proposal}
                  aria-label="Proposals created for upcoming deadlines"
                >
                  <div
                    className="h-full rounded-full bg-zo-orange transition-[width] duration-300 ease-out"
                    style={{
                      width:
                        dueSoonCounts.all === 0
                          ? "0%"
                          : `${Math.min(
                              100,
                              (dueSoonCounts.has_proposal /
                                dueSoonCounts.all) *
                                100
                            )}%`,
                    }}
                  />
                </div>
              </div>

              <div
                className="hidden h-8 w-px shrink-0 bg-zo-border sm:block"
                aria-hidden
              />

              <div
                className="flex min-w-0 flex-1 flex-nowrap items-center gap-1.5 overflow-x-auto"
                role="group"
                aria-label={`Filter by due within ${DUE_SOON_DAYS} days`}
              >
                {dueSoonChips.map((chip) => {
                  const active = dueSoonMode === chip.id;
                  const count = dueSoonCounts[chip.id];
                  return (
                    <button
                      key={chip.id}
                      type="button"
                      onClick={() => changeDueSoonMode(chip.id)}
                      aria-pressed={active}
                      title={`Filter: ${chip.label} · click again to clear`}
                      className={`inline-flex min-h-9 shrink-0 items-center gap-1 rounded-full border px-2.5 py-1.5 text-xs font-semibold transition-smooth sm:text-sm ${
                        active
                          ? "border-zo-orange bg-zo-orange text-white shadow-sm"
                          : "border-zo-border bg-white text-foreground hover:border-zo-orange/40"
                      }`}
                    >
                      {chip.icon === "check" ? (
                        <IconCheck
                          className={`h-3.5 w-3.5 shrink-0 ${
                            active ? "text-white" : "text-foreground"
                          }`}
                          aria-hidden
                        />
                      ) : null}
                      {chip.icon === "clock" ? (
                        <IconClock
                          className={`h-3.5 w-3.5 shrink-0 ${
                            active ? "text-white" : "text-foreground"
                          }`}
                          aria-hidden
                        />
                      ) : null}
                      <span>{chip.label}</span>
                      <span
                        className={`inline-flex min-w-[1.25rem] items-center justify-center rounded-md px-1 py-0.5 text-[11px] font-bold tabular-nums ${
                          active
                            ? "bg-white text-zo-orange"
                            : "bg-[#f1f3f2] text-zo-text-secondary"
                        }`}
                      >
                        {count}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          ) : null}
        </div>
      </div>

      {showFilters ? (
        <div className="border-b border-zo-border px-4 py-4 sm:px-6 lg:px-8">
          <OutlineTabs
            tabs={tabsWithCounts}
            activeTab={activeFilter}
            onChange={(id) => changeFilter(id as FilterTab)}
          />
          {(activeFilter === "overdue" ||
            activeFilter === "score_gt_3" ||
            activeFilter === "awaiting_packet") &&
          filtered.length > 0 ? (
            <div className="mt-3 flex flex-wrap items-center gap-3">
              <button
                type="button"
                onClick={toggleAllFiltered}
                className="text-xs font-semibold text-zo-teal hover:text-zo-orange"
              >
                {allFilteredSelected
                  ? "Clear selection"
                  : `Select all ${filtered.length} in this filter`}
              </button>
              <span className="text-[11px] text-zo-text-muted">
                {activeFilter === "overdue"
                  ? overdueWithProposal.length > 0
                    ? `Past due date · ${overdueWithProposal.length} with proposals kept by Delete overdue`
                    : "Past due date"
                  : activeFilter === "awaiting_packet"
                    ? "Fit already ran — waiting on the complete RFP packet, then re-run Fit to score"
                    : "Overall Go Score greater than 3"}
              </span>
            </div>
          ) : null}
          {bulkError ? (
            <p className="mt-2 text-xs text-zo-danger" role="alert">
              {bulkError}
            </p>
          ) : null}
        </div>
      ) : null}

      {/* Mobile / tablet cards */}
      <div className="divide-y divide-zo-border lg:hidden">
        {filtered.length === 0 ? (
          <p className="px-4 py-12 text-center text-sm text-zo-text-muted sm:px-6">
            {searchQuery.trim()
              ? `No RFPs match “${searchQuery.trim()}”.`
              : "No RFPs match this filter."}
          </p>
        ) : (
          filtered.map((rfp) => (
            <motion.article
              key={rfp.id}
              className="group px-4 py-5 sm:px-6"
              initial={{ opacity: 0, y: 8 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.32, ease: expoOutEase }}
            >
              <div className="flex items-start justify-between gap-3">
                <label className="mt-1 shrink-0">
                  <input
                    type="checkbox"
                    checked={selectedIds.has(rfp.id)}
                    onChange={() => toggleOne(rfp.id)}
                    className="h-4 w-4 rounded border-zo-border text-zo-orange focus:ring-zo-orange"
                    aria-label={`Select ${rfp.title}`}
                  />
                </label>
                <div className="min-w-0 flex-1">
                  <Link
                    href={`/rfps/${rfp.id}`}
                    className="block font-semibold leading-snug text-foreground transition-colors group-hover:text-zo-orange"
                  >
                    {rfp.title}
                  </Link>
                  <RfpRowMeta rfp={rfp} />
                </div>
                <div className="flex shrink-0 items-center">
                  <DeleteRfpButton
                    rfpId={rfp.id}
                    title={rfp.title}
                    variant="table"
                  />
                </div>
              </div>
            </motion.article>
          ))
        )}
      </div>

      {/* Desktop table */}
      <div className="custom-scrollbar hidden overflow-x-auto lg:block">
        <table className="w-full min-w-[920px] text-left">
          <thead>
            <tr className="border-b border-zo-border bg-[var(--zo-surface)] text-[11px] font-bold uppercase tracking-[0.12em] text-zo-text-secondary">
              <th className="w-10 px-4 py-4 lg:px-6">
                <input
                  type="checkbox"
                  checked={allFilteredSelected}
                  onChange={toggleAllFiltered}
                  disabled={filtered.length === 0}
                  className="h-4 w-4 rounded border-zo-border text-zo-orange focus:ring-zo-orange disabled:opacity-40"
                  aria-label="Select all RFPs in this filter"
                />
              </th>
              <th className="px-4 py-4 lg:px-6">RFP</th>
              <th className="px-4 py-4">Client</th>
              <th className="px-4 py-4">Intake</th>
              <th className="px-4 py-4">Workflow step</th>
              <th className="px-4 py-4">Due</th>
              <th className="px-4 py-4">Go Score</th>
              <th className="px-4 py-4">Go/No-Go</th>
              <th className="w-24 px-4 py-4 text-right">Actions</th>
            </tr>
          </thead>
          <motion.tbody
            key={activeFilter}
            className="divide-y divide-zo-border"
            initial="hidden"
            animate="visible"
            variants={{
              visible: { transition: { staggerChildren: 0.035 } },
            }}
          >
            {filtered.length === 0 ? (
              <tr>
                <td
                  colSpan={9}
                  className="px-8 py-16 text-center text-sm text-zo-text-muted"
                >
                  {searchQuery.trim()
                    ? `No RFPs match “${searchQuery.trim()}”.`
                    : "No RFPs match this filter."}
                </td>
              </tr>
            ) : (
              filtered.map((rfp) => {
                const due = daysUntil(rfp.dueDate);
                const workflow = getWorkflowStepDisplay(rfp);
                const goScore = rfpGoScore(rfp);
                const scale5 = goScore !== null && goScore <= 5;
                const displayGoNoGo = alignGoNoGoRecommendation(
                  rfp.goNoGo,
                  goScore
                );
                return (
                  <motion.tr
                    key={rfp.id}
                    variants={rowVariants}
                    className="group border-b border-zo-border/60 transition-colors duration-200 hover:bg-[var(--zo-hover-bg)]"
                  >
                    <td className="px-4 py-5 align-top lg:px-6">
                      <input
                        type="checkbox"
                        checked={selectedIds.has(rfp.id)}
                        onChange={() => toggleOne(rfp.id)}
                        className="h-4 w-4 rounded border-zo-border text-zo-orange focus:ring-zo-orange"
                        aria-label={`Select ${rfp.title}`}
                      />
                    </td>
                    <td className="px-4 py-5 lg:px-6">
                      <div className="min-w-0">
                        <Link
                          href={`/rfps/${rfp.id}`}
                          className="block max-w-md font-semibold leading-snug text-foreground transition-colors group-hover:text-zo-orange"
                        >
                          {rfp.title}
                        </Link>
                        <RfpRowMeta rfp={rfp} />
                        {rfp.assignedTo ? (
                          <p className="mt-1.5 text-xs text-zo-text-muted">
                            Assigned · {rfp.assignedTo}
                          </p>
                        ) : null}
                      </div>
                    </td>
                    <td className="px-4 py-5 align-top">
                      <p className="font-medium text-zo-text-secondary">
                        {rfp.client}
                      </p>
                    </td>
                    <td className="px-4 py-5 align-top">
                      <RfpIntakeLine rfp={rfp} stacked />
                    </td>
                    <td className="px-4 py-5 align-top">
                      <p className="text-sm font-semibold text-foreground">
                        {workflow.label}
                      </p>
                      <p
                        className="mt-1 max-w-[14rem] text-xs leading-snug text-zo-text-muted"
                        title={workflow.hint}
                      >
                        {workflow.hint}
                      </p>
                    </td>
                    <td className="px-4 py-5 align-top">
                      <p className="text-sm font-medium">
                        {formatDate(rfp.dueDate)}
                      </p>
                      <p
                        className={`mt-1 text-xs font-semibold ${
                          due.urgent ? "text-zo-danger" : "text-zo-text-muted"
                        }`}
                      >
                        {due.label}
                      </p>
                    </td>
                    <td className="px-4 py-5 align-top">
                      {goScore !== null ? (
                        <span
                          className={`font-heading text-lg font-bold ${
                            scale5
                              ? goScore >= 4
                                ? "text-green-600"
                                : goScore >= 3
                                  ? "text-zo-orange"
                                  : "text-zo-danger"
                              : goScore >= 85
                                ? "text-green-600"
                                : goScore >= 70
                                  ? "text-zo-orange"
                                  : "text-zo-danger"
                          }`}
                        >
                          {scale5 ? `${goScore}/5` : goScore}
                        </span>
                      ) : (
                        <span
                          className="text-zo-text-muted"
                          title={
                            isGoNoGoUnscored(rfp)
                              ? "No score yet — attach the full RFP and re-run Fit"
                              : undefined
                          }
                        >
                          —
                        </span>
                      )}
                    </td>
                    <td className="px-4 py-5 align-top">
                      {isGoNoGoUnscored(rfp) ? (
                        <AwaitingPacketBadge rfp={rfp} />
                      ) : displayGoNoGo === "go" ? (
                        <GoSign />
                      ) : (
                        <GoNoGoBadge recommendation={displayGoNoGo} />
                      )}
                    </td>
                    <td className="px-4 py-5 align-top">
                      <div className="flex justify-end">
                        <DeleteRfpButton
                          rfpId={rfp.id}
                          title={rfp.title}
                          variant="table"
                        />
                      </div>
                    </td>
                  </motion.tr>
                );
              })
            )}
          </motion.tbody>
        </table>
      </div>
      {bulkModal}
    </section>
  );
}

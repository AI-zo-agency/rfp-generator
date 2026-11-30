"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { formatDateTime } from "@/lib/format";
import type { DashboardStats, GeneratedLastWeekItem } from "@/types/rfp";
import { FadeInItem, FadeInStagger } from "./ui/FadeIn";

interface SummaryCardsProps {
  stats: DashboardStats;
  totalRfps: number;
  publicSector: number;
  subconsultant: number;
  generatedLastWeek?: GeneratedLastWeekItem[];
}

function CardIcon({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex h-12 w-12 shrink-0 items-center justify-center rounded-xl bg-[#ef5018]/12 text-[#ef5018]">
      {children}
    </div>
  );
}

export function SummaryCards({
  stats,
  totalRfps,
  publicSector,
  subconsultant,
  generatedLastWeek = [],
}: SummaryCardsProps) {
  const [modalOpen, setModalOpen] = useState(false);
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  useEffect(() => {
    if (!modalOpen) return;
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setModalOpen(false);
    }
    window.addEventListener("keydown", onKey);
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      window.removeEventListener("keydown", onKey);
      document.body.style.overflow = prev;
    };
  }, [modalOpen]);

  const createdCount = stats.proposalsGeneratedLastWeek ?? generatedLastWeek.length;

  const cards = [
    {
      id: "total",
      label: "Total RFPs",
      value: totalRfps,
      icon: (
        <svg className="h-6 w-6" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={1.75}>
          <path strokeLinecap="round" strokeLinejoin="round" d="M19.5 14.25v-2.625a3.375 3.375 0 00-3.375-3.375h-1.5A1.125 1.125 0 0113.5 7.125v-1.5a3.375 3.375 0 00-3.375-3.375H8.25m0 12.75h7.5m-7.5 3H12M10.5 2.25H5.625c-.621 0-1.125.504-1.125 1.125v17.25c0 .621.504 1.125 1.125 1.125h12.75c.621 0 1.125-.504 1.125-1.125V11.25a9 9 0 00-9-9z" />
        </svg>
      ),
    },
    {
      id: "public",
      label: "Public Sector",
      value: publicSector,
      icon: (
        <svg className="h-6 w-6" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={1.75}>
          <path strokeLinecap="round" strokeLinejoin="round" d="M2.25 21h19.5m-18-18v18m10.5-18v18m6-13.5V21M6.75 6.75h.75m-.75 3h.75m-.75 3h.75m3-6h.75m-.75 3h.75m-.75 3h.75M6.75 21v-3.375c0-.621.504-1.125 1.125-1.125h2.25c.621 0 1.125.504 1.125 1.125V21M3 3h12m-.75 4.5H21m-3.75 3.75h.008v.008h-.008v-.008zm0 3h.008v.008h-.008v-.008zm0 3h.008v.008h-.008v-.008z" />
        </svg>
      ),
    },
    {
      id: "pipeline",
      label: "Active Pipeline",
      value: stats.activeRfps,
      sub: `${subconsultant} subconsultant · ${stats.pendingGoNoGo} pending`,
      icon: (
        <svg className="h-6 w-6" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={1.75}>
          <path strokeLinecap="round" strokeLinejoin="round" d="M18 18.72a9.094 9.094 0 003.741-.479 3 3 0 00-4.682-2.72m.94 3.198l.001.031c0 .225-.012.447-.037.666A11.944 11.944 0 0112 21c-2.17 0-4.207-.576-5.963-1.584A6.062 6.062 0 016 18.719m12 0a5.971 5.971 0 00-.941-3.197m0 0A5.995 5.995 0 0012 12.75a5.995 5.995 0 00-5.058 2.772m0 0a3 3 0 00-4.681 2.72 8.986 8.986 0 003.74.477m.94-3.197a5.971 5.971 0 00-.94 3.197M15 6.75a3 3 0 11-6 0 3 3 0 016 0zm6 3a2.25 2.25 0 11-4.5 0 2.25 2.25 0 014.5 0zm-13.5 0a2.25 2.25 0 11-4.5 0 2.25 2.25 0 014.5 0z" />
        </svg>
      ),
    },
    {
      id: "created",
      label: "Proposals created",
      value: createdCount,
      sub: "Mon–Sun week · Ralph created · click to view",
      clickable: true,
      icon: (
        <svg className="h-6 w-6" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={1.75}>
          <path strokeLinecap="round" strokeLinejoin="round" d="M16.862 4.487l1.687-1.688a1.875 1.875 0 112.652 2.652L10.582 16.07a4.5 4.5 0 01-1.897 1.13L6 18l.8-2.685a4.5 4.5 0 011.13-1.897l8.932-8.931zm0 0L19.5 7.125M18 14v4.75A2.25 2.25 0 0115.75 21H5.25A2.25 2.25 0 013 18.75V8.25A2.25 2.25 0 015.25 6H10" />
        </svg>
      ),
    },
  ];

  const modal =
    mounted && modalOpen
      ? createPortal(
          <div
            className="fixed inset-0 z-[200] flex items-center justify-center p-4 sm:p-6"
            role="dialog"
            aria-modal="true"
            aria-labelledby="generated-last-week-title"
          >
            <button
              type="button"
              className="absolute inset-0 bg-black/60 backdrop-blur-sm"
              aria-label="Close dialog"
              onClick={() => setModalOpen(false)}
            />
            <div className="zo-card relative z-10 flex max-h-[min(36rem,85vh)] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-zo-border bg-[var(--zo-card-bg)] text-foreground shadow-2xl">
              <div className="flex shrink-0 items-start justify-between gap-4 border-b border-zo-border px-6 py-5">
                <div>
                  <h2
                    id="generated-last-week-title"
                    className="font-heading text-xl font-semibold text-foreground"
                  >
                    Proposals created
                  </h2>
                  <p className="mt-1 text-sm text-zo-text-secondary">
                    Mon–Sun week · {createdCount} Ralph created
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => setModalOpen(false)}
                  className="shrink-0 rounded-lg border border-zo-border px-3 py-1.5 text-sm text-zo-text-muted transition-smooth hover:border-zo-orange hover:text-foreground"
                >
                  Close
                </button>
              </div>

              <div className="min-h-0 flex-1 overflow-y-auto px-6 py-4">
                {generatedLastWeek.length === 0 ? (
                  <p className="py-8 text-center text-sm text-zo-text-muted">
                    No proposals generated in the last 7 days yet.
                  </p>
                ) : (
                  <ul className="divide-y divide-zo-border">
                    {generatedLastWeek.map((item) => (
                      <li key={item.rfpId} className="py-3 first:pt-0 last:pb-0">
                        <Link
                          href={`/rfps/${encodeURIComponent(item.rfpId)}`}
                          className="group block rounded-xl px-2 py-2 transition-smooth hover:bg-[#f8f9f8]"
                          onClick={() => setModalOpen(false)}
                        >
                          <p className="text-sm font-semibold text-foreground group-hover:text-zo-orange">
                            {item.rfpTitle}
                          </p>
                          <p className="mt-1 text-xs text-zo-text-secondary">
                            {item.client || "—"}
                            {item.generatedAt ? (
                              <>
                                <span className="mx-1.5 text-zo-border">·</span>
                                Created {formatDateTime(item.generatedAt)}
                              </>
                            ) : null}
                            <span className="mx-1.5 text-zo-border">·</span>
                            {item.filledCount}/{item.sectionCount} sections
                          </p>
                        </Link>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          </div>,
          document.body
        )
      : null;

  return (
    <>
      <FadeInStagger className="grid gap-4 sm:grid-cols-2 sm:gap-5 lg:grid-cols-4">
        {cards.map((card) => {
          const clickable = "clickable" in card && card.clickable;
          const sharedClass =
            "zo-card flex h-full w-full items-center gap-4 p-5 text-left transition-all duration-300 hover:-translate-y-0.5 hover:shadow-lg sm:gap-5 sm:p-6 md:p-7";

          const body = (
            <>
              <CardIcon>{card.icon}</CardIcon>
              <div className="min-w-0">
                <p className="font-heading text-3xl font-normal tracking-tight text-foreground md:text-4xl">
                  {card.value}
                </p>
                <p className="mt-1 text-sm font-medium text-zo-text-secondary">
                  {card.label}
                </p>
                {"sub" in card && card.sub ? (
                  <p className="mt-0.5 text-xs text-zo-text-muted">{card.sub}</p>
                ) : null}
              </div>
            </>
          );

          return (
            <FadeInItem key={card.id}>
              {clickable ? (
                <button
                  type="button"
                  onClick={() => setModalOpen(true)}
                  className={`${sharedClass} cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-zo-orange/40`}
                  aria-haspopup="dialog"
                  aria-expanded={modalOpen}
                >
                  {body}
                </button>
              ) : (
                <div className={sharedClass}>{body}</div>
              )}
            </FadeInItem>
          );
        })}
      </FadeInStagger>
      {modal}
    </>
  );
}

"use client";

import { Check, Circle } from "lucide-react";

type WorkspaceStep = { label: string; state?: "current" | "done" | "idle" };

export function WorkspaceCommandBar({ steps, status }: { steps: WorkspaceStep[]; status?: string }) {
  return (
    <div className="workspace-command-bar">
      <div className="workspace-steps" aria-label="工作区流程">
        {steps.map((step, index) => {
          const state = step.state || "idle";
          return (
            <div key={`${step.label}-${index}`} className={`workspace-step workspace-step-${state}`}>
              {state === "done" ? <Check size={13} aria-hidden /> : <Circle size={10} aria-hidden />}
              <span>{step.label}</span>
              {index < steps.length - 1 ? <span className="workspace-step-separator" aria-hidden /> : null}
            </div>
          );
        })}
      </div>
      {status ? <div className="workspace-command-status">{status}</div> : null}
    </div>
  );
}

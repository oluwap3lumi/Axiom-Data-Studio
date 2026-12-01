"use client";

import { useParams } from "next/navigation";

import { PageHeader } from "@/components/shell";
import { ErrorNotice, Loading } from "@/components/ui";
import { WorkflowEditor } from "@/components/workflow/editor";
import { useProject, useWorkflow } from "@/lib/api/hooks";

export default function WorkflowEditorPage() {
  const { projectId, workflowId } = useParams<{ projectId: string; workflowId: string }>();
  const project = useProject(projectId);
  const workflow = useWorkflow(workflowId);
  if (workflow.error) return <ErrorNotice error={workflow.error} />;
  if (!workflow.data) return <Loading />;
  return (
    <>
      <PageHeader
        crumbs={[
          { href: "/projects", label: "Projects" },
          { href: `/projects/${projectId}`, label: project.data?.name ?? "Project" },
          { href: `/projects/${projectId}/workflows`, label: "Workflows" },
        ]}
        title={workflow.data.name}
        subtitle="Drafts autosave. Running saves an immutable revision and executes it with pinned inputs."
      />
      <WorkflowEditor workflow={workflow.data} projectId={projectId} />
    </>
  );
}

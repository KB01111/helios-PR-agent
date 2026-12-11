import { OrganizationProfile, useOrganization, useUser } from "@clerk/react";
import { ShieldCheck, Users } from "@phosphor-icons/react";
import { PageTitle } from "@/components/page";
import { Badge, Button, Card, CodeChip, Empty, PageSkeleton, SectionCard, StatusPill, relTime } from "@/components/ui";
import { useApi, useQuery, type AuditEntry, type MemberEntry } from "@/lib/api";

function memberId(m: MemberEntry): string {
  return String(m.userId ?? m.user_id ?? "—");
}
function auditTime(a: AuditEntry): string {
  return relTime(a.ts ?? a.timestamp ?? a.created_at ?? null);
}
function auditUser(a: AuditEntry): string {
  return String(a.user ?? a.userId ?? a.user_id ?? "—");
}

export default function TeamPage() {
  const api = useApi();
  const meQ = useQuery(() => api.tenancyMe());
  const membersQ = useQuery(() => api.tenancyMembers());
  const auditQ = useQuery(() => api.tenancyAudit(100));
  const { organization, membership, isLoaded: orgLoaded } = useOrganization();
  const { user } = useUser();

  const me = meQ.data;
  const members: MemberEntry[] = membersQ.data?.items ?? membersQ.data?.members ?? [];
  const audit: AuditEntry[] = auditQ.data?.items ?? auditQ.data?.entries ?? auditQ.data?.audit ?? [];
  const role = me?.role || (membership?.role ?? "") || "";
  const readOnly = role === "viewer";
  const memberCount = me?.membersCount ?? (members.length || undefined);

  if ((meQ.loading && !meQ.data) || (membersQ.loading && !membersQ.data && !membersQ.error)) {
    // tenancy endpoints may 404/403 before backend rollout; only block on the /me load
    if (meQ.loading && !meQ.data) return <PageSkeleton cards={2} />;
  }

  return (
    <div className="grid gap-5">
      <PageTitle
        eyebrow="Platform"
        title="Team & access"
        badge={role ? <StatusPill tone={readOnly ? "warning" : "success"}>Your role: {role}</StatusPill> : undefined}
        description="Workspace membership, roles and audit trail. Organization membership itself is managed in Clerk."
        actions={<Button variant="outline" size="sm" onClick={() => { void meQ.reload(); void membersQ.reload(); void auditQ.reload(); }}>Refresh</Button>}
      />

      {meQ.error && (
        <div className="rounded-xl border border-warning/35 bg-warning/10 px-4 py-3 text-xs leading-relaxed text-warning">
          Tenancy info is not available yet ({meQ.error}). Showing Clerk organization management below; member and audit data will appear once the tenancy endpoints are live.
          <Button size="xs" variant="outline" className="ml-2" onClick={() => void meQ.reload()}>Retry</Button>
        </div>
      )}
      {readOnly && (
        <div className="rounded-xl border border-info/35 bg-info/10 px-4 py-3 text-xs text-info">
          You have a viewer (read-only) role ({role}): you can browse reviews, runs, and memory, but write actions are declined. Members can also review, fix, and edit memory; organization settings remain admin-only and are managed in Clerk.
        </div>
      )}

      <div className="grid gap-5 lg:grid-cols-2">
        <SectionCard icon={<Users />} title="Your workspace" description="Tenant resolved for your signed-in user.">
          <dl className="grid gap-2.5 text-sm">
            <div className="flex flex-wrap items-center justify-between gap-2"><dt className="text-xs text-muted-foreground">Tenant ID</dt><dd>{me?.tenantId ? <CodeChip copyText={me.tenantId}>{me.tenantId}</CodeChip> : <span className="text-muted-foreground">—</span>}</dd></div>
            <div className="flex flex-wrap items-center justify-between gap-2"><dt className="text-xs text-muted-foreground">Organization (Clerk)</dt><dd className="text-xs font-medium text-foreground">{orgLoaded ? (organization?.name ?? "No active organization") : user?.organizationMemberships?.[0]?.organization?.name ?? "—"}</dd></div>
            <div className="flex flex-wrap items-center justify-between gap-2"><dt className="text-xs text-muted-foreground">Your role</dt><dd>{role ? <Badge tone="accent">{role}</Badge> : <span className="text-muted-foreground">—</span>}</dd></div>
            <div className="flex flex-wrap items-center justify-between gap-2"><dt className="text-xs text-muted-foreground">Members</dt><dd className="font-mono text-xs tabular-nums text-foreground">{memberCount ?? "—"}</dd></div>
            <div className="flex flex-wrap items-center justify-between gap-2"><dt className="text-xs text-muted-foreground">Legacy / single-tenant</dt><dd>{me ? <Badge tone={me.legacy ? "warning" : "success"}>{me.legacy ? "legacy" : "tenant-scoped"}</Badge> : <span className="text-muted-foreground">—</span>}</dd></div>
            {me?.userId && <div className="flex flex-wrap items-center justify-between gap-2"><dt className="text-xs text-muted-foreground">User ID</dt><dd><CodeChip copyText={me.userId}>{me.userId.slice(0, 24)}</CodeChip></dd></div>}
          </dl>
        </SectionCard>

        <SectionCard icon={<ShieldCheck />} title="Single sign-on & provisioning" description="Managed in Clerk organization settings.">
          <p className="text-sm leading-relaxed text-muted-foreground">
            Single sign-on (SAML/OIDC), SCIM provisioning and invites are managed in Clerk organization settings. Use the organization
            profile below to invite members, change roles, and configure SSO for this workspace.
          </p>
        </SectionCard>

        <SectionCard icon={<Users />} title="Members" description="Memberships reported by the backend tenancy service." padded={false} className="lg:col-span-2">
          {membersQ.error ? (
            <div className="p-4"><p className="text-xs leading-relaxed text-muted-foreground">Member list unavailable ({membersQ.error}). Manage members in Clerk below.</p></div>
          ) : members.length ? (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead><tr className="border-b border-border/80 bg-surface-subtle/70 text-muted-foreground"><th className="px-5 py-2.5 font-medium">User</th><th className="px-5 py-2.5 font-medium">Role</th><th className="px-5 py-2.5 font-medium">Updated</th></tr></thead>
                <tbody>
                  {members.map((m, i) => (
                    <tr key={`${memberId(m)}-${i}`} className="border-b border-border/60 last:border-0">
                      <td className="px-5 py-2.5 font-mono text-foreground">{memberId(m)}</td>
                      <td className="px-5 py-2.5">{m.role ? <Badge tone="accent">{m.role}</Badge> : "—"}</td>
                      <td className="px-5 py-2.5 font-mono text-muted-foreground">{relTime(m.updated_at ?? null)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <Empty title="No members reported yet" icon={<Users className="size-5" />}>Members managed in Clerk will appear here once the tenancy service reports them.</Empty>
          )}
        </SectionCard>

        <SectionCard icon={<ShieldCheck />} title="Audit log" description="Recent tenancy and access events (read-only)." padded={false} className="lg:col-span-2">
          {auditQ.error ? (
            <div className="p-4 text-xs leading-relaxed text-muted-foreground">Audit log unavailable for your role or not yet enabled ({auditQ.error}).</div>
          ) : audit.length ? (
            <div className="max-h-96 overflow-y-auto overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead><tr className="border-b border-border/80 bg-surface-subtle/70 text-muted-foreground"><th className="px-5 py-2.5 font-medium">Time</th><th className="px-5 py-2.5 font-medium">User</th><th className="px-5 py-2.5 font-medium">Role</th><th className="px-5 py-2.5 font-medium">Action</th><th className="px-5 py-2.5 font-medium">Target</th></tr></thead>
                <tbody>
                  {audit.map((a, i) => (
                    <tr key={i} className="border-b border-border/60 last:border-0">
                      <td className="px-5 py-2.5 font-mono whitespace-nowrap text-muted-foreground">{auditTime(a)}</td>
                      <td className="px-5 py-2.5 font-mono text-foreground">{auditUser(a)}</td>
                      <td className="px-5 py-2.5">{a.role ? <Badge>{a.role}</Badge> : "—"}</td>
                      <td className="px-5 py-2.5 text-foreground">{a.action ?? "—"}</td>
                      <td className="px-5 py-2.5 font-mono text-muted-foreground">{a.target ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <Empty title="No audit events yet" icon={<ShieldCheck className="size-5" />}>Access and tenancy changes will be recorded here.</Empty>
          )}
        </SectionCard>
      </div>

      <Card className="overflow-hidden p-2 sm:p-4">
        <OrganizationProfile />
      </Card>

    </div>
  );
}

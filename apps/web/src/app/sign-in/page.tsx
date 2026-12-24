// Server mode: the page people land on when signed out or when sign-in fails. Signing in
// itself happens at the organisation's identity provider (OIDC); Axiom never sees passwords.
import Link from "next/link";

const REASONS: Record<string, string> = {
  cancelled: "Sign-in was cancelled at the identity provider.",
  expired: "The sign-in attempt expired or was already used. Please try again.",
  wrong_browser: "The sign-in was started in a different browser or tab session. Please start again here.",
  not_allowed: "This account is not allowed to use this Axiom deployment. Ask an administrator.",
  disabled: "This account has been disabled. Ask an administrator.",
  sign_in_failed: "The identity provider's answer could not be verified, so you were not signed in.",
  sign_in_unavailable: "The identity provider could not be reached. Try again shortly.",
  provider_error: "The identity provider reported an error.",
};

type Props = { searchParams: Promise<{ error?: string; signed_out?: string; return_to?: string }> };

export default async function SignInPage({ searchParams }: Props) {
  const { error, signed_out: signedOut, return_to: returnTo } = await searchParams;
  const back = returnTo && returnTo.startsWith("/") && !returnTo.startsWith("//") ? returnTo : "/projects";
  const message = error ? (REASONS[error] ?? "Sign-in did not complete. Please try again.") : null;
  return (
    <div className="mx-auto max-w-sm rounded-lg border border-line bg-surface p-6">
      <p className="flex items-center gap-2">
        <span aria-hidden className="grid h-6 w-6 place-items-center rounded bg-accent font-mono text-[12px] font-bold text-accent-ink">
          Ax
        </span>
        <span className="text-[13px] font-semibold text-ink">Axiom Data Studio</span>
      </p>
      <h1 className="mt-4 text-[20px] font-semibold tracking-tight text-ink">Sign in</h1>
      {signedOut && !message && (
        <p role="status" className="mt-2 text-[13px] text-ink-2">
          You have signed out.
        </p>
      )}
      {message && (
        <p role="alert" className="mt-2 rounded-md border border-danger bg-danger-soft px-3 py-2 text-[13px] text-ink">
          {message}
        </p>
      )}
      <p className="mt-3 text-[13px] text-ink-2">Use your organisation account. You will come back here afterwards.</p>
      <a
        href={`/api/axiom/auth/login?return_to=${encodeURIComponent(back)}`}
        className="mt-4 inline-flex h-8 items-center rounded-md border border-transparent bg-accent px-3 text-[13px] font-medium text-accent-ink hover:bg-accent-hover"
      >
        Continue to sign-in
      </a>
      <p className="mt-6 text-[11px] text-ink-3">
        Running Axiom on your own computer? Local mode needs no sign-in: <Link href="/projects" className="underline">open projects</Link>.
      </p>
    </div>
  );
}

"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { FormEvent, Suspense, useState } from "react";
import toast from "react-hot-toast";
import { getMe } from "@/lib/api";
import { confirmRedirectUrl, safeNextPath } from "@/lib/auth-redirect";
import { authConfigured, createClient } from "@/lib/supabase/client";

function isUnconfirmed(message: string): boolean {
  return /email not confirmed/i.test(message);
}

function LoginForm() {
  const router = useRouter();
  const params = useSearchParams();
  const next = safeNextPath(params.get("next"), "/watchlist");
  const confirmFailed = params.get("error") === "confirm" || params.get("error") === "auth";
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [loading, setLoading] = useState(false);
  const [needsConfirm, setNeedsConfirm] = useState(confirmFailed);
  const [resending, setResending] = useState(false);

  if (!authConfigured()) {
    return (
      <div className="max-w-md mx-auto mt-16 text-center space-y-3">
        <h1 className="text-2xl font-black text-zinc-100">Auth not configured</h1>
        <p className="text-sm text-zinc-500">
          Set <code className="text-zinc-300">NEXT_PUBLIC_SUPABASE_URL</code> and{" "}
          <code className="text-zinc-300">NEXT_PUBLIC_SUPABASE_ANON_KEY</code> to enable sign-in.
        </p>
        <Link href="/watchlist" className="text-sm text-emerald-400 hover:underline">
          Continue without auth →
        </Link>
      </div>
    );
  }

  const resendConfirmation = async () => {
    if (!email) {
      toast.error("Enter the email you signed up with");
      return;
    }
    setResending(true);
    try {
      const supabase = createClient();
      const { error } = await supabase.auth.resend({
        type: "signup",
        email,
        options: { emailRedirectTo: confirmRedirectUrl(window.location.origin) },
      });
      if (error) throw error;
      toast.success("Confirmation email sent. Open the newest link.");
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : "Could not resend the email");
    } finally {
      setResending(false);
    }
  };

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setLoading(true);
    try {
      const supabase = createClient();
      const { error } = await supabase.auth.signInWithPassword({ email, password });
      if (error) throw error;
      toast.success("Signed in");
      let dest = next;
      if (!params.get("next")) {
        try {
          const me = await getMe();
          if (!me.has_sgw) dest = "/account";
        } catch {
          /* watchlist still loads and asks them to connect */
        }
      }
      router.replace(dest);
      router.refresh();
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "Sign in failed";
      if (isUnconfirmed(message)) {
        setNeedsConfirm(true);
        toast.error("Confirm your email before signing in");
      } else {
        toast.error(message);
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="max-w-md mx-auto mt-12">
      <h1 className="text-3xl font-black text-zinc-100 tracking-tight mb-2">Sign in</h1>
      <p className="text-sm text-zinc-500 mb-8">
        New here?{" "}
        <Link href="/signup" className="text-emerald-400 hover:underline">
          Create an account
        </Link>
      </p>
      {(needsConfirm || confirmFailed) && (
        <div className="mb-5 rounded-xl border border-amber-800/50 bg-amber-950/30 px-4 py-3 text-sm text-amber-200">
          <p>
            {confirmFailed
              ? "That confirmation link is invalid or expired. Request a new one, then open the newest email."
              : "This account still needs a confirmed email. Open the newest confirmation link, or send another."}
          </p>
          <button
            type="button"
            onClick={() => void resendConfirmation()}
            disabled={resending}
            className="mt-3 text-sm font-semibold text-emerald-400 hover:text-emerald-300 disabled:opacity-50"
          >
            {resending ? "Sending…" : "Resend confirmation email"}
          </button>
        </div>
      )}
      <form onSubmit={onSubmit} className="space-y-4">
        <label className="block">
          <span className="text-xs text-zinc-500 font-medium">Email</span>
          <input
            type="email"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            className="mt-1 w-full bg-zinc-900 border border-zinc-800 rounded-xl px-3 py-2.5 text-sm text-zinc-100 focus:outline-none focus:border-zinc-600"
          />
        </label>
        <label className="block">
          <span className="text-xs text-zinc-500 font-medium">Password</span>
          <input
            type="password"
            required
            minLength={6}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="mt-1 w-full bg-zinc-900 border border-zinc-800 rounded-xl px-3 py-2.5 text-sm text-zinc-100 focus:outline-none focus:border-zinc-600"
          />
        </label>
        <button
          type="submit"
          disabled={loading}
          className="w-full bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 text-white font-semibold rounded-xl py-2.5 text-sm transition-colors"
        >
          {loading ? "Signing in…" : "Sign in"}
        </button>
      </form>
      <p className="mt-6 text-center text-xs text-zinc-600">
        <Link href="/reset-password" className="hover:text-zinc-400">
          Forgot password?
        </Link>
      </p>
    </div>
  );
}

export default function LoginPage() {
  return (
    <Suspense>
      <LoginForm />
    </Suspense>
  );
}

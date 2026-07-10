import React, { useRef, useState } from 'react';
import { v2API } from '../api/clientV2';
import { useV2Store } from '../api/storeV2';

interface EvidenceFile {
  filename: string | null;
  mime: string | null;
  size_bytes: number | null;
  uploaded_at: string | null;
}

interface AIAnalysis {
  suggested_score: number | null;
  observations: string | null;
  confidence: string | null;
  analyzed_at: string | null;
  key_findings?: string[] | null;
}

interface EvidenceWidgetProps {
  assessmentId: number;
  questionId: number;
  evidenceFile?: EvidenceFile | null;
  aiAnalysis?: AIAnalysis | null;
  /** Persisted evidence verification status (from GET /responses). */
  evidenceStatus?: string | null;
  /** Persisted evidence grade A–D (set on human acceptance). */
  evidenceGrade?: string | null;
  /** Called when AI returns a suggested score and the auditor adopts it as their answer. */
  onAcceptSuggestedScore?: (score: number) => void;
  disabled?: boolean;
}

const ACCEPTED_EXTENSIONS = '.pdf,.png,.jpg,.jpeg';

const GRADE_MULTIPLIERS: Record<string, string> = {
  A: '×1.00',
  B: '×0.95',
  C: '×0.85',
  D: '×0.75',
};

const formatBytes = (n: number | null) => {
  if (n == null) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
};

const confidenceColor = (c: string | null | undefined) => {
  if (c === 'HIGH') return 'var(--ok)';
  if (c === 'LOW') return 'var(--danger)';
  return 'var(--warn)';
};

export const EvidenceWidget: React.FC<EvidenceWidgetProps> = ({
  assessmentId,
  questionId,
  evidenceFile,
  aiAnalysis,
  evidenceStatus,
  evidenceGrade,
  onAcceptSuggestedScore,
  disabled,
}) => {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const { uploadEvidence, deleteEvidence, analyzeEvidence, setEvidenceStatus } = useV2Store();
  const [busy, setBusy] = useState<null | 'upload' | 'analyze' | 'delete' | 'preview' | 'verify'>(null);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [verdict, setVerdict] = useState<{
    accepted: boolean;
    ai_verdict: 'relevant' | 'irrelevant' | 'unclear';
    ai_reason: string | null;
  } | null>(null);
  const [reviewGrade, setReviewGrade] = useState<'A' | 'B' | 'C' | 'D'>('A');
  const [reviewNote, setReviewNote] = useState('');

  const isImage = evidenceFile?.mime?.startsWith('image/');

  const handleUpload = async (file: File) => {
    setError(null);
    setVerdict(null);
    setBusy('upload');
    try {
      const res = await uploadEvidence(assessmentId, questionId, file);
      setVerdict(res);
      setPreviewUrl(null);
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || 'Upload failed');
    } finally {
      setBusy(null);
    }
  };

  const handleAnalyze = async () => {
    setError(null);
    setBusy('analyze');
    try {
      await analyzeEvidence(assessmentId, questionId);
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || 'AI analysis failed');
    } finally {
      setBusy(null);
    }
  };

  const handleDelete = async () => {
    if (!evidenceFile) return;
    if (!confirm(`Remove "${evidenceFile.filename || 'evidence'}"?`)) return;
    setError(null);
    setVerdict(null);
    setBusy('delete');
    try {
      await deleteEvidence(assessmentId, questionId);
      if (previewUrl) {
        URL.revokeObjectURL(previewUrl);
        setPreviewUrl(null);
      }
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || 'Delete failed');
    } finally {
      setBusy(null);
    }
  };

  const handleShowPreview = async () => {
    if (previewUrl) {
      window.open(previewUrl, '_blank');
      return;
    }
    setBusy('preview');
    try {
      const blob = await v2API.fetchEvidenceBlob(assessmentId, questionId);
      const url = URL.createObjectURL(blob);
      setPreviewUrl(url);
      window.open(url, '_blank');
    } catch (e: any) {
      setError(e?.message || 'Could not load preview');
    } finally {
      setBusy(null);
    }
  };

  const handleVerify = async (target: 'accepted' | 'rejected' | 'pending_verification') => {
    setError(null);
    setBusy('verify');
    try {
      await setEvidenceStatus(assessmentId, questionId, {
        status: target,
        ...(target === 'accepted' ? { evidence_grade: reviewGrade } : {}),
        ...(reviewNote.trim() ? { note: reviewNote.trim() } : {}),
      });
      setReviewNote('');
      // Persisted status is now authoritative — drop the transient verdict banner.
      setVerdict(null);
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || 'Failed to update evidence status');
    } finally {
      setBusy(null);
    }
  };

  const hasFile = !!evidenceFile;
  const hasAI = !!aiAnalysis && aiAnalysis.analyzed_at;
  const keyFindings = (aiAnalysis?.key_findings || []).filter(Boolean);

  // Banner status: persisted status wins; fall back to the transient upload
  // verdict right after an upload (before responses are reloaded).
  const persistedStatus =
    evidenceStatus && evidenceStatus !== 'not_required' ? evidenceStatus : null;
  const transientStatus = verdict
    ? verdict.ai_verdict === 'relevant'
      ? 'pending_verification'
      : verdict.ai_verdict === 'irrelevant'
      ? 'rejected'
      : 'pending_evidence'
    : null;
  const status = persistedStatus ?? transientStatus;

  const showBanner = status != null && (status !== 'pending_evidence' || hasFile);
  const showReviewControls =
    hasFile &&
    !disabled &&
    (status === 'pending_verification' || status === 'rejected' || status === 'pending_evidence');
  const requiresNote = status === 'rejected';

  const bannerTone = (() => {
    switch (status) {
      case 'accepted':
        return {
          bg: 'rgba(13,138,94,0.08)',
          bd: 'rgba(13,138,94,0.30)',
          fg: 'var(--ok)',
          icon: '✓',
          label: 'Evidence accepted — full credit',
        };
      case 'pending_verification':
        return {
          bg: 'rgba(59,130,246,0.08)',
          bd: 'rgba(59,130,246,0.30)',
          fg: 'var(--accent)',
          icon: '◔',
          label: 'AI judged relevant — awaiting reviewer acceptance',
        };
      case 'rejected':
        return {
          bg: 'rgba(194,83,60,0.08)',
          bd: 'rgba(194,83,60,0.35)',
          fg: 'var(--danger)',
          icon: '⚠',
          label: 'Rejected — not valid evidence',
        };
      default: // pending_evidence with a file present
        return {
          bg: 'rgba(184,134,11,0.08)',
          bd: 'rgba(184,134,11,0.35)',
          fg: 'var(--warn)',
          icon: '⏸',
          label: 'Not counted — could not be verified',
        };
    }
  })();

  return (
    <div
      style={{
        marginTop: 10,
        padding: 10,
        borderRadius: 8,
        border: '1px dashed var(--line)',
        background: 'var(--surface-2)',
        fontSize: 12.5,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <span style={{ fontWeight: 600, color: 'var(--ink)' }}>Evidence</span>
          {hasFile ? (
            <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>
              {evidenceFile?.filename} · {formatBytes(evidenceFile?.size_bytes || null)}
            </span>
          ) : (
            <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>
              Attach a photo, screenshot, or PDF
            </span>
          )}
        </div>
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          <input
            ref={fileInputRef}
            type="file"
            accept={ACCEPTED_EXTENSIONS}
            style={{ display: 'none' }}
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) handleUpload(f);
              if (fileInputRef.current) fileInputRef.current.value = '';
            }}
          />
          {hasFile && (
            <button
              type="button"
              className="btn sm ghost"
              onClick={handleShowPreview}
              disabled={busy !== null || disabled}
            >
              {busy === 'preview' ? '…' : 'View'}
            </button>
          )}
          <button
            type="button"
            className="btn sm"
            onClick={() => fileInputRef.current?.click()}
            disabled={busy !== null || disabled}
          >
            {busy === 'upload' ? 'Uploading…' : hasFile ? 'Replace' : 'Upload'}
          </button>
          {hasFile && (
            <button
              type="button"
              className="btn sm danger"
              onClick={handleDelete}
              disabled={busy !== null || disabled}
            >
              {busy === 'delete' ? '…' : 'Remove'}
            </button>
          )}
          {hasFile && (
            <button
              type="button"
              className="btn sm primary"
              onClick={handleAnalyze}
              disabled={busy !== null || disabled}
              title={isImage ? 'Analyze image with OpenAI vision' : 'Analyze document with OpenAI'}
            >
              {busy === 'analyze' ? 'Analyzing…' : hasAI ? 'Re-analyze' : 'Analyze with AI'}
            </button>
          )}
        </div>
      </div>

      {error && (
        <div style={{ marginTop: 8, color: 'var(--danger)', fontSize: 11.5 }}>
          {error}
        </div>
      )}

      {showBanner && (
        <div
          style={{
            marginTop: 8,
            padding: '8px 10px',
            borderRadius: 6,
            background: bannerTone.bg,
            border: `1px solid ${bannerTone.bd}`,
            fontSize: 11.5,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span style={{ color: bannerTone.fg, fontWeight: 700 }}>
              {bannerTone.icon} Reliability reviewer · {bannerTone.label}
            </span>
            {status === 'accepted' && evidenceGrade && (
              <span
                style={{
                  fontFamily: "'JetBrains Mono', monospace",
                  fontSize: 10,
                  fontWeight: 700,
                  padding: '2px 7px',
                  borderRadius: 4,
                  background: 'rgba(13,138,94,0.14)',
                  border: '1px solid rgba(13,138,94,0.30)',
                  color: 'var(--ok)',
                  letterSpacing: '0.05em',
                }}
                title={`Evidence grade ${evidenceGrade} (${GRADE_MULTIPLIERS[evidenceGrade] || ''})`}
              >
                GRADE {evidenceGrade} {GRADE_MULTIPLIERS[evidenceGrade] || ''}
              </span>
            )}
          </div>
          {verdict?.ai_reason && (
            <div style={{ marginTop: 3, color: 'var(--ink-2)', lineHeight: 1.45 }}>{verdict.ai_reason}</div>
          )}
          {status === 'rejected' && (
            <div style={{ marginTop: 3, color: 'var(--muted)' }}>
              This file does not count toward scoring confidence. Upload evidence that actually
              addresses the question, or a reviewer can override with a note below.
            </div>
          )}
          {status === 'pending_verification' && (
            <div style={{ marginTop: 3, color: 'var(--muted)' }}>
              The AI gate found this relevant, but scores ≥ 4 stay capped at 3.0 until a reviewer
              accepts the evidence.
            </div>
          )}
          {status === 'pending_evidence' && hasFile && (
            <div style={{ marginTop: 3, color: 'var(--muted)' }}>
              It does not count toward confidence yet. Re-run “Analyze with AI”, replace it with
              clearer evidence, or a reviewer can verify it manually below.
            </div>
          )}
          {status === 'accepted' && (
            <div style={{ marginTop: 6 }}>
              <button
                type="button"
                className="btn sm ghost"
                onClick={() => handleVerify('pending_verification')}
                disabled={busy !== null || disabled}
                title="Revoke acceptance — evidence returns to awaiting review and the grade is cleared"
              >
                {busy === 'verify' ? '…' : 'Revoke acceptance'}
              </button>
            </div>
          )}
        </div>
      )}

      {showReviewControls && (
        <div
          style={{
            marginTop: 8,
            padding: '8px 10px',
            borderRadius: 6,
            background: 'var(--surface)',
            border: '1px solid var(--line)',
          }}
        >
          <div
            style={{
              fontSize: 10.5,
              color: 'var(--muted)',
              textTransform: 'uppercase',
              letterSpacing: '0.08em',
              fontWeight: 600,
              marginBottom: 6,
            }}
          >
            Reviewer verification
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <label style={{ color: 'var(--muted)', fontSize: 11.5 }}>
              Grade{' '}
              <select
                value={reviewGrade}
                onChange={(e) => setReviewGrade(e.target.value as 'A' | 'B' | 'C' | 'D')}
                disabled={busy !== null}
                style={{ fontSize: 12, padding: '3px 6px' }}
              >
                {(['A', 'B', 'C', 'D'] as const).map((g) => (
                  <option key={g} value={g}>
                    {g} ({GRADE_MULTIPLIERS[g]})
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              className="btn sm primary"
              onClick={() => handleVerify('accepted')}
              disabled={busy !== null || (requiresNote && !reviewNote.trim())}
              title={
                requiresNote
                  ? 'Overriding a rejection requires a note'
                  : 'Accept this file as valid evidence — lifts the 3.0 cap for this question'
              }
            >
              {busy === 'verify' ? '…' : 'Accept evidence'}
            </button>
            {status !== 'rejected' && (
              <button
                type="button"
                className="btn sm danger"
                onClick={() => handleVerify('rejected')}
                disabled={busy !== null}
              >
                Reject
              </button>
            )}
            {status === 'pending_evidence' && (
              <button
                type="button"
                className="btn sm ghost"
                onClick={() => handleVerify('pending_verification')}
                disabled={busy !== null}
                title="Mark as relevant, pending acceptance (overrides an unsure AI verdict)"
              >
                Mark relevant
              </button>
            )}
          </div>
          {requiresNote && (
            <input
              type="text"
              value={reviewNote}
              onChange={(e) => setReviewNote(e.target.value)}
              placeholder="Required: why are you overriding the rejection?"
              disabled={busy !== null}
              style={{
                marginTop: 8,
                width: '100%',
                padding: '6px 8px',
                borderRadius: 6,
                border: '1px solid var(--line)',
                background: 'var(--surface-2)',
                color: 'var(--ink)',
                fontSize: 12,
              }}
            />
          )}
          <div style={{ marginTop: 6, color: 'var(--muted)', fontSize: 10.5 }}>
            Grades discount the score contribution: A ×1.00 · B ×0.95 · C ×0.85 · D ×0.75.
            Every accept/reject is recorded in the audit log.
          </div>
        </div>
      )}

      {hasAI && aiAnalysis && (
        <div
          style={{
            marginTop: 10,
            padding: 10,
            borderRadius: 6,
            background: 'var(--surface)',
            border: '1px solid var(--line)',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
            <div style={{ display: 'flex', alignItems: 'baseline', gap: 8 }}>
              <span style={{ fontSize: 11, color: 'var(--muted)', textTransform: 'uppercase', letterSpacing: '0.08em', fontWeight: 600 }}>
                AI suggestion
              </span>
              {aiAnalysis.suggested_score != null && (
                <span style={{ fontFamily: "'Instrument Serif', serif", fontSize: 22, color: 'var(--accent)', lineHeight: 1 }}>
                  {aiAnalysis.suggested_score.toFixed(1)}
                  <span style={{ fontFamily: "'JetBrains Mono', monospace", fontSize: 10, color: 'var(--muted)', marginLeft: 2 }}>/5</span>
                </span>
              )}
              <span style={{ color: confidenceColor(aiAnalysis.confidence), fontSize: 11, fontWeight: 600 }}>
                {aiAnalysis.confidence}
              </span>
            </div>
            {aiAnalysis.suggested_score != null && onAcceptSuggestedScore && (
              <button
                type="button"
                className="btn sm"
                onClick={() => onAcceptSuggestedScore(Math.round(aiAnalysis.suggested_score!))}
                disabled={disabled}
                title="Sets your numeric answer to the AI-suggested score. Does NOT verify the evidence."
              >
                Use as my answer
              </button>
            )}
          </div>
          {aiAnalysis.observations && (
            <div style={{ marginTop: 6, color: 'var(--ink-2)', lineHeight: 1.5, fontSize: 12 }}>
              {aiAnalysis.observations}
            </div>
          )}
          {keyFindings.length > 0 && (
            <ul style={{ margin: '6px 0 0', paddingLeft: 18, color: 'var(--ink-2)', fontSize: 11.5, lineHeight: 1.5 }}>
              {keyFindings.map((f, i) => (
                <li key={i}>{f}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
};

export default EvidenceWidget;

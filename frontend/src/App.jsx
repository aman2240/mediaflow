import React, { useState, useRef, useCallback } from "react";
import "./App.css";

const API = import.meta.env.VITE_API_URL || "http://localhost:8000";

const OPERATIONS = [
  { value: "thumbnail",     label: "🖼  Extract Thumbnail",  desc: "Grab a frame at ~2 sec" },
  { value: "compress",      label: "📦  Compress Video",     desc: "Shrink size with H.264" },
  { value: "extract_audio", label: "🎵  Extract Audio",      desc: "Rip audio as MP3" },
];

const STAGE_LABELS = {
  queued:      "Queued …",
  downloading: "Downloading media …",
  processing:  "Running FFmpeg …",
  finalizing:  "Wrapping up …",
  done:        "Complete!",
};

function ProgressBar({ progress, stage }) {
  return (
    <div className="progress-wrap">
      <div className="progress-track">
        <div
          className="progress-fill"
          style={{ width: `${progress}%` }}
        />
      </div>
      <div className="progress-meta">
        <span className="stage-label">{STAGE_LABELS[stage] || stage}</span>
        <span className="pct">{progress}%</span>
      </div>
    </div>
  );
}

function ResultPanel({ job, operation }) {
  const outputUrl = `${API}${job.output}`;

  if (job.status === "error") {
    return (
      <div className="result-card error-card">
        <div className="error-icon">⚠</div>
        <h3>Processing Failed</h3>
        <p className="error-msg">{job.message}</p>
      </div>
    );
  }

  return (
    <div className="result-card success-card">
      <div className="result-header">
        <span className="success-badge">✓ Done</span>
        <a
          href={`${API}/download/${job.filename}`}
          download={job.filename}
          className="download-btn"
        >
          ↓ Download
        </a>
      </div>

      {operation === "thumbnail" && (
        <div className="media-frame">
          <img src={outputUrl} alt="Extracted thumbnail" className="thumb-img" />
        </div>
      )}

      {operation === "compress" && (
        <div className="media-frame">
          <video controls className="video-player">
            <source src={outputUrl} type="video/mp4" />
            Your browser does not support the video tag.
          </video>
        </div>
      )}

      {operation === "extract_audio" && (
        <div className="media-frame audio-frame">
          <div className="audio-icon">♫</div>
          <audio controls className="audio-player">
            <source src={outputUrl} type="audio/mpeg" />
            Your browser does not support the audio element.
          </audio>
        </div>
      )}
    </div>
  );
}

export default function App() {
  const [url, setUrl]           = useState("");
  const [operation, setOp]      = useState("thumbnail");
  const [job, setJob]           = useState(null);
  const [loading, setLoading]   = useState(false);
  const pollRef                 = useRef(null);

  const stopPolling = () => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  };

  const pollStatus = useCallback((jobId) => {
    pollRef.current = setInterval(async () => {
      try {
        const res  = await fetch(`${API}/status/${jobId}`);
        const data = await res.json();
        setJob(data);

        if (data.status === "success" || data.status === "error") {
          stopPolling();
          setLoading(false);
        }
      } catch {
        stopPolling();
        setJob({ status: "error", message: "Lost connection to server." });
        setLoading(false);
      }
    }, 1200);
  }, []);

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!url.trim()) return;

    stopPolling();
    setLoading(true);
    setJob({ status: "pending", stage: "queued", progress: 0 });

    try {
      const res  = await fetch(`${API}/process`, {
        method:  "POST",
        headers: { "Content-Type": "application/json" },
        body:    JSON.stringify({ url: url.trim(), operation }),
      });
      const data = await res.json();

      if (!res.ok) {
        setJob({ status: "error", message: data.detail || "Request failed." });
        setLoading(false);
        return;
      }

      pollStatus(data.job_id);
    } catch (err) {
      setJob({ status: "error", message: "Cannot reach the API server." });
      setLoading(false);
    }
  };

  const inProgress = loading && job && job.status !== "success" && job.status !== "error";

  return (
    <div className="app">
      {/* ── Header ── */}
      <header className="header">
        <div className="logo">
          <span className="logo-icon">▶</span>
          <span className="logo-text">MediaFlow</span>
        </div>
        <p className="tagline">Download · Process · Export</p>
      </header>

      <main className="main">
        {/* ── Form ── */}
        <section className="card form-card">
          <h2 className="card-title">Process a Media File</h2>

          <form onSubmit={handleSubmit} className="form">
            <label className="field-label">Media URL</label>
            <input
              className="url-input"
              type="url"
              placeholder="https://example.com/video.mp4"
              value={url}
              onChange={e => setUrl(e.target.value)}
              required
              disabled={loading}
            />

            <label className="field-label">Operation</label>
            <div className="op-grid">
              {OPERATIONS.map(op => (
                <label
                  key={op.value}
                  className={`op-tile ${operation === op.value ? "op-active" : ""}`}
                >
                  <input
                    type="radio"
                    name="operation"
                    value={op.value}
                    checked={operation === op.value}
                    onChange={() => setOp(op.value)}
                    disabled={loading}
                  />
                  <span className="op-label">{op.label}</span>
                  <span className="op-desc">{op.desc}</span>
                </label>
              ))}
            </div>

            <button
              type="submit"
              className={`submit-btn ${loading ? "submit-loading" : ""}`}
              disabled={loading}
            >
              {loading ? (
                <><span className="spinner" /> Processing …</>
              ) : (
                "Run →"
              )}
            </button>
          </form>
        </section>

        {/* ── Progress / Result ── */}
        {job && (
          <section className="card result-section">
            {inProgress && (
              <ProgressBar progress={job.progress || 0} stage={job.stage || "queued"} />
            )}
            {(job.status === "success" || job.status === "error") && (
              <ResultPanel job={job} operation={operation} />
            )}
          </section>
        )}
      </main>

      <footer className="footer">
        Built with FastAPI + FFmpeg + React
      </footer>
    </div>
  );
}

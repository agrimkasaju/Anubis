import React, { useState, useEffect, useCallback } from 'react';
import { NexusHeader } from './components/NexusHeader';
import { JobBridgeCard } from './components/JobBridgeCard';
import { JobPipelineCard } from './components/JobPipelineCard';
import { JobHistoryCard } from './components/JobHistoryCard';
import { OrionAssistantPanel } from './components/OrionAssistantPanel';
import { StockIntelligenceCard, StockSyncEvent } from './components/StockIntelligenceCard';
import { SystemStatusCard } from './components/SystemStatusCard';
import { AuthModal } from './components/AuthModal';
import { initAuthToken, getStoredToken } from './utils/auth';
import { fetchPendingJob, fetchPipelineStatus } from './api/client';
import { PendingJob, PipelineStatus, SystemMeta, JobPendingResponse } from './types/orion';

export const App: React.FC = () => {
  const [token, setToken] = useState('');
  const [pendingBridge, setPendingBridge] = useState<JobPendingResponse | null>(null);
  const [pipelineStatus, setPipelineStatus] = useState<PipelineStatus | null>(null);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [isBridgeLoading, setIsBridgeLoading] = useState(false);
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [stockSyncEvent, setStockSyncEvent] = useState<StockSyncEvent>({ seq: 0 });
  const [systemMeta, setSystemMeta] = useState<SystemMeta>({
    tailscaleAddr: '',
    remoteLlmHost: '',
    isAuthed: false,
  });

  // Initialize Auth Token on Mount and Scrub Address Bar
  useEffect(() => {
    const initialToken = initAuthToken();
    setToken(initialToken);

    // Read injected meta tags
    const tailscaleMeta = document.querySelector('meta[name="tailscale-addr"]')?.getAttribute('content') || '';
    const remoteLlmMeta = document.querySelector('meta[name="remote-llm-host"]')?.getAttribute('content') || '';

    setSystemMeta({
      tailscaleAddr: tailscaleMeta,
      remoteLlmHost: remoteLlmMeta,
      isAuthed: Boolean(initialToken),
    });

    if (!initialToken) {
      setAuthModalOpen(true);
    }
  }, []);

  const refreshFeeds = useCallback(async () => {
    setIsRefreshing(true);
    setIsBridgeLoading(true);

    try {
      // 1. Fetch Pending Job or Batch
      const jobRes = await fetchPendingJob();
      setPendingBridge(jobRes.pending ? jobRes : null);
    } catch {
      // If unauthorized, job bridge remains null
    } finally {
      setIsBridgeLoading(false);
    }

    try {
      // 2. Fetch Pipeline Status
      const pipeRes = await fetchPipelineStatus();
      setPipelineStatus(pipeRes);
    } catch {
      // Ignore background pipeline status error
    } finally {
      setIsRefreshing(false);
    }
  }, []);

  // Initial load and dynamic periodic poll (speeds up to 2s when tailoring is active)
  useEffect(() => {
    refreshFeeds();
    const isTailoringActive =
      pendingBridge?.status === 'selected' ||
      pendingBridge?.stage === 'tailoring' ||
      Boolean(pipelineStatus?.running);
    const pollInterval = isTailoringActive ? 2000 : 4000;
    const interval = setInterval(() => {
      refreshFeeds();
    }, pollInterval);
    return () => clearInterval(interval);
  }, [refreshFeeds, token, pendingBridge?.status, pendingBridge?.stage, pipelineStatus?.running]);

  const handleManualRefresh = useCallback(() => {
    void refreshFeeds();
    setStockSyncEvent((prev) => ({ seq: prev.seq + 1 }));
  }, [refreshFeeds]);

  const handleStockUpdated = useCallback((symbol?: string) => {
    setStockSyncEvent((prev) => ({ seq: prev.seq + 1, symbol }));
  }, []);

  const handleAuthSuccess = () => {
    const updatedToken = getStoredToken();
    setToken(updatedToken);
    setSystemMeta((prev) => ({ ...prev, isAuthed: Boolean(updatedToken) }));
    handleManualRefresh();
  };

  return (
    <div className="min-h-screen flex flex-col bg-[#06090F] selection:bg-cyan-500 selection:text-black">
      {/* Top HUD Header */}
      <NexusHeader
        onRefresh={handleManualRefresh}
        isRefreshing={isRefreshing}
        isAuthed={Boolean(token)}
        onOpenAuth={() => setAuthModalOpen(true)}
      />

      {/* Main Responsive Grid Layout */}
      <main className="max-w-7xl mx-auto w-full p-3 sm:p-5 md:p-6 flex-1 grid grid-cols-1 lg:grid-cols-12 gap-5 lg:gap-6">
        {/* Left Column (7 cols on desktop): Job Automation */}
        <div className="lg:col-span-7 flex flex-col space-y-5 lg:space-y-6">
          <JobBridgeCard
            pendingBridge={pendingBridge}
            isLoading={isBridgeLoading}
            onRefresh={refreshFeeds}
          />

          <JobPipelineCard
            status={pipelineStatus}
            onRefresh={refreshFeeds}
          />

          <JobHistoryCard
            onHistoryChange={refreshFeeds}
          />
        </div>

        {/* Right Column (5 cols on desktop): Orion Assistant (top), Stock Intelligence & Telemetry */}
        <div className="lg:col-span-5 flex flex-col space-y-5 lg:space-y-6">
          <OrionAssistantPanel
            isAuthed={Boolean(token)}
            onStockUpdated={handleStockUpdated}
          />

          <StockIntelligenceCard stockSyncEvent={stockSyncEvent} />

          <SystemStatusCard meta={systemMeta} />
        </div>
      </main>

      {/* Auth Modal */}
      <AuthModal
        isOpen={authModalOpen}
        onClose={() => setAuthModalOpen(false)}
        onSuccess={handleAuthSuccess}
      />
    </div>
  );
};

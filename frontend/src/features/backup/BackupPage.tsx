import { useState, useEffect, useCallback } from "react";
import { Plus, Archive } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { BackupList } from "./BackupList";
import { BackupWizard } from "./BackupWizard";
import { RestoreWizard } from "./RestoreWizard";
import { RefreshButton } from "@/components/shared/RefreshButton";
import { apiClient, apiErrorMessage, apiFetch, buildEndpoint, type ApiError } from "@/lib/api";
import { useProjectContext } from "@/contexts/ProjectContext";
import { useProviderContext } from "@/contexts/ProviderContext";
import { toast } from "sonner";
import {
  type Backup,
  type BackupCreate,
  type BackupListResponse,
  formatBytes,
} from "@/types/backup";

/**
 * #2202: download a backup through the same credentialed request as every other read (a plain link would carry no
 * credential, so with sign-in on it would be refused), and save it from a blob under the server's file name.
 */
export async function downloadBackup(backup: { id: string | number; name: string }): Promise<void> {
  const response = await apiFetch(`backup/${backup.id}/download`);
  if (!response.ok) {
    const error: ApiError = await response.json().catch(() => ({ message: `HTTP ${response.status}` }));
    throw new Error(apiErrorMessage(error, "Failed to download backup"));
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = downloadName(response.headers.get("Content-Disposition"), `${backup.name}.zip`);
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  // Revoked once the click has handed the blob to the download.
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

/** The file name the server gives a download (Content-Disposition), or the fallback. */
function downloadName(disposition: string | null, fallback: string): string {
  const encoded = disposition?.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
  if (encoded) {
    try {
      return decodeURIComponent(encoded);
    } catch {
      return fallback;
    }
  }
  return disposition?.match(/filename="?([^";]+)"?/i)?.[1] ?? fallback;
}

export function BackupPage() {
  const { activeProject } = useProjectContext();
  const projectPath = activeProject?.path;
  const { selectedProviderId, selectedProvider } = useProviderContext();
  const [backups, setBackups] = useState<Backup[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showCreateWizard, setShowCreateWizard] = useState(false);
  const [showRestoreWizard, setShowRestoreWizard] = useState(false);
  const [selectedBackup, setSelectedBackup] = useState<Backup | null>(null);

  const fetchBackups = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const endpoint = buildEndpoint("backup/list", {
        project_path: projectPath,
      });
      const response = await apiClient<BackupListResponse>(endpoint);
      
      // Fetch detailed info for each backup to get dependency info
      const detailedBackups = await Promise.all(
        response.backups.map(async (backup) => {
          try {
            const detailed = await apiClient<Backup>(`backup/${backup.id}`);
            return detailed;
          } catch {
            return backup;
          }
        })
      );
      
      setBackups(detailedBackups);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to fetch backups");
      toast.error("Failed to load backups");
    } finally {
      setLoading(false);
    }
  }, [projectPath]);

  useEffect(() => {
    fetchBackups();
  }, [fetchBackups]);

  const handleCreate = async (backupData: BackupCreate): Promise<Backup> => {
    try {
      const endpoint = buildEndpoint("backup/create");
      const backup = await apiClient<Backup>(endpoint, {
        method: "POST",
        body: JSON.stringify(backupData),
      });
      toast.success("Backup created successfully");
      await fetchBackups();
      return backup;
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to create backup");
      throw err;
    }
  };

  const handleRestore = (backup: Backup) => {
    if (backup.scope === "codex") {
      toast.error("Codex backups are export-only; automatic restore is not supported");
      return;
    }
    setSelectedBackup(backup);
    setShowRestoreWizard(true);
  };

  const handleRestoreComplete = async () => {
    toast.success("Backup restored successfully");
    await fetchBackups();
  };

  const handleDownload = async (backup: Backup) => {
    try {
      await downloadBackup(backup);
      toast.success("Download started");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to download backup");
    }
  };

  const handleDelete = async (backup: Backup) => {
    try {
      const endpoint = buildEndpoint(`backup/${backup.id}`, {
        project_path: activeProject?.path,
      });
      await apiClient(endpoint, { method: "DELETE" });
      toast.success("Backup deleted");
      await fetchBackups();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to delete backup");
    }
  };

  const totalSize = backups.reduce((acc, b) => acc + b.size_bytes, 0);
  const backupsWithDeps = backups.filter((b) => b.has_dependencies).length;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-start justify-between">
        <div>
          <h1 className="text-3xl font-bold flex items-center gap-2">
            <Archive className="h-8 w-8" />
            Backup & Restore
          </h1>
          <p className="text-muted-foreground mt-1">
            {selectedProviderId === "codex-cli"
              ? "Create redacted Codex config exports for download"
              : "Create and manage configuration backups with dependency tracking"}
          </p>
          {selectedProviderId === "codex-cli" && selectedProvider && (
            <p className="text-xs text-muted-foreground mt-1">
              Provider: {selectedProvider.display_name}
            </p>
          )}
        </div>
        <div className="flex gap-2">
          <RefreshButton onClick={fetchBackups} loading={loading} />
          <Button onClick={() => setShowCreateWizard(true)}>
            <Plus className="h-4 w-4 mr-2" />
            Create Backup
          </Button>
        </div>
      </div>

      {/* Error Display */}
      {error && (
        <Card className="border-destructive">
          <CardHeader>
            <CardTitle className="text-destructive">Error</CardTitle>
            <CardDescription>{error}</CardDescription>
          </CardHeader>
        </Card>
      )}

      {/* Stats */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <Card>
          <CardHeader className="pb-3">
            <CardDescription className="flex items-center gap-2">
              <Archive className="h-4 w-4 text-primary" />
              Total Backups
            </CardDescription>
            <CardTitle className="text-3xl">{backups.length}</CardTitle>
          </CardHeader>
        </Card>
        <Card>
          <CardHeader className="pb-3">
            <CardDescription>Total Size</CardDescription>
            <CardTitle className="text-3xl">{formatBytes(totalSize)}</CardTitle>
          </CardHeader>
        </Card>
        <Card>
          <CardHeader className="pb-3">
            <CardDescription>With Dependencies</CardDescription>
            <CardTitle className="text-3xl">{backupsWithDeps}</CardTitle>
          </CardHeader>
        </Card>
      </div>

      {/* Backup List */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Archive className="h-5 w-5 text-primary" />
            Available Backups
          </CardTitle>
          <CardDescription>Your saved configuration backups</CardDescription>
        </CardHeader>
        <CardContent>
          {loading ? (
            <div className="text-center py-8 text-muted-foreground">Loading...</div>
          ) : (
            <BackupList
              backups={backups}
              onRestore={handleRestore}
              onDownload={handleDownload}
              onDelete={handleDelete}
            />
          )}
        </CardContent>
      </Card>

      {/* Create Wizard */}
      <BackupWizard
        open={showCreateWizard}
        onOpenChange={setShowCreateWizard}
        onCreate={handleCreate}
        currentProjectPath={activeProject?.path}
        providerId={selectedProviderId}
      />

      {/* Restore Wizard */}
      <RestoreWizard
        open={showRestoreWizard}
        onOpenChange={(open) => {
          setShowRestoreWizard(open);
          if (!open) setSelectedBackup(null);
        }}
        backup={selectedBackup}
        onRestoreComplete={handleRestoreComplete}
        projectPath={activeProject?.path}
      />
    </div>
  );
}

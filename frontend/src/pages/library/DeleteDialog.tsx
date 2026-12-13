import { useState } from "react";
import { Trash2 } from "lucide-react";
import { errorMessage } from "../../api";
import { Modal } from "../../components/Modal";
import { Spinner } from "../../components/ui";
import { useToast } from "../../components/Toast";

export function DeleteDialog({ title, path, hiddenTitles = [], onConfirm, onClose }: {
  title: string;
  path: string;
  hiddenTitles?: string[];
  onConfirm: (deleteFiles: boolean, addExclusion: boolean) => Promise<void>;
  onClose: () => void;
}) {
  const [confirmed, setConfirmed] = useState(false);
  const [files, setFiles] = useState(false);
  const [exclude, setExclude] = useState(false);
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  return (
    <Modal
      title={title}
      size="sm"
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Abbrechen
          </button>
          <button
            className="btn btn-danger"
            disabled={busy || (hiddenTitles.length > 0 && !confirmed)}
            onClick={async () => {
              setBusy(true);
              try {
                await onConfirm(files, exclude);
              } catch (e) {
                toast.error("Löschen fehlgeschlagen", errorMessage(e));
                setBusy(false);
              }
            }}
          >
            {busy ? <Spinner size={14} /> : <Trash2 size={15} />} Löschen
          </button>
        </>
      }
    >
      <p>Die Auswahl wird aus der Bibliothek entfernt.</p>
      {hiddenTitles.length > 0 && (
        <div className="alert alert-error" role="alert" style={{ display: "block" }}>
          <strong>{hiddenTitles.length} ausgeblendete Einträge sind ebenfalls ausgewählt.</strong>
          <ul style={{ maxHeight: "10rem", overflowY: "auto" }}>
            {hiddenTitles.map((name, i) => <li key={i}>{name}</li>)}
          </ul>
          <label className="checkbox">
            <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
            Ausgeblendete Einträge ebenfalls löschen
          </label>
        </div>
      )}
      <p className="mono small break">{path}</p>
      <label className="checkbox mt">
        <input type="checkbox" checked={files} onChange={(e) => setFiles(e.target.checked)} /> <strong>Dateien löschen</strong> – den kompletten Ordner von der Festplatte entfernen
      </label>
      {files && <div className="alert alert-error mt-sm">Achtung: Der Ordner wird gelöscht (bzw. in den Papierkorb verschoben, falls einer eingerichtet ist).</div>}
      <label className="checkbox mt-sm">
        <input type="checkbox" checked={exclude} onChange={(e) => setExclude(e.target.checked)} /> Nicht erneut über Import-Listen oder Sammlungen hinzufügen
      </label>
    </Modal>
  );
}

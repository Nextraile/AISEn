import type { ReactNode } from "react";

interface EmptyStateProps {
  icon?: ReactNode;
  title: string;
  description: string;
  details?: string[];
  action?: ReactNode;
}

/** Centered placeholder for "nothing searched yet" and "nothing found". */
export default function EmptyState({ icon, title, description, details, action }: EmptyStateProps) {
  return (
    <div className="empty-state">
      {icon && <div className="empty-state-icon">{icon}</div>}
      <h3 className="empty-state-title">{title}</h3>
      <p className="empty-state-description">{description}</p>
      {details && details.length > 0 && (
        <ul className="empty-state-details">
          {details.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      )}
      {action && <div className="empty-state-action">{action}</div>}
    </div>
  );
}

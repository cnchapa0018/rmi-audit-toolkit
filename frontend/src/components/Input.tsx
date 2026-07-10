import React, { InputHTMLAttributes } from 'react';

interface InputProps extends InputHTMLAttributes<HTMLInputElement> {
  label?: string;
  error?: string;
  fullWidth?: boolean;
}

export const Input: React.FC<InputProps> = ({
  label,
  error,
  fullWidth = true,
  className,
  style,
  ...props
}) => {
  return (
    <div className="field" style={{ width: fullWidth ? '100%' : 'auto' }}>
      {label && <label className="field-label">{label}</label>}
      <input
        className={`field-input ${className || ''}`}
        style={{
          borderColor: error ? 'rgba(194, 83, 60, 0.5)' : undefined,
          ...style,
        }}
        {...props}
      />
      {error && <div className="field-error">{error}</div>}
    </div>
  );
};


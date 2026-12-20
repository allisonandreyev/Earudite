import React from "react";

export default class DiagnosticErrorBoundary extends React.Component {
    constructor(props) {
        super(props);
        this.state = {
            failed: false
        };
    }

    static getDerivedStateFromError(error) {
        return {
            failed: true,
            errorType: error instanceof TypeError
                ? "TypeError"
                : error instanceof ReferenceError
                    ? "ReferenceError"
                    : "Error",
            errorMessage: (() => {
                const message = String(error?.message || "");
                const reactError = message.match(
                    /Minified React error #\d+/
                );
                if (reactError) return reactError[0];

                const safePatterns = [
                    /^Cannot read properties of (undefined|null) \(reading '[a-zA-Z0-9_$]+'\)$/,
                    /^Cannot read property '[a-zA-Z0-9_$]+' of (undefined|null)$/,
                    /^[a-zA-Z0-9_$]+ is not defined$/,
                    /^[a-zA-Z0-9_$.]+ is not a function$/
                ];

                return safePatterns.some(p => p.test(message))
                    ? message
                    : "Exception details withheld.";
            })()
        };
    }

    render() {
        if (this.state.failed) {
            return (
                <div style={{
                    position: "fixed",
                    top: "20px",
                    left: "20px",
                    right: "20px",
                    padding: "24px",
                    background: "#fff",
                    color: "#222",
                    border: "2px solid #d64545",
                    borderRadius: "8px",
                    zIndex: 99999
                }}>
                    <h2>Earudite rendering error</h2>
                    <pre style={{whiteSpace: "pre-wrap"}}>
                        {this.props.name}
                        {"\\n"}
                        {this.state.errorType}
                        {"\\n"}
                        {this.state.errorMessage}
                    </pre>
                    <button onClick={() => window.location.reload()}>
                        Reload page
                    </button>
                </div>
            );
        }

        return this.props.children;
    }
}

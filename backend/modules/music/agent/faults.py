class ModelFault(RuntimeError):
    """A paid-model failure must never become a recoverable music-source error."""

    agent_policy_error = True

    def __init__(self, message, *, code='MODEL_STOP', details=None):
        super().__init__(message)
        self.public_error = {'code':code, 'message':message, 'retryable':False, 'details':details or {}}


class ModelOutputError(ModelFault):
    def __init__(self, message, *, details=None):
        super().__init__(message, code='MODEL_INVALID_RESPONSE', details=details)


class SourceFault(RuntimeError):
    def __init__(self, code, message, *, retryable=True, business_code=None):
        super().__init__(message)
        self.code, self.message = code, message
        self.retryable, self.business_code = retryable, business_code


class ToolInputError(SourceFault):
    def __init__(self, message):
        super().__init__("INVALID_TOOL_ARGUMENTS", message, retryable=False)

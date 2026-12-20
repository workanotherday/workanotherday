"""What a deployed instance has to be given before it will start, with throwaway keys."""

import base64

DEPLOYED = {
    "WAD_DEBUG": "0",
    "WAD_SECRET_KEY": "deployment-secret-key",
    "WAD_TWO_FACTOR_KEY": base64.b64encode(b"deployment-two-factor-key-32-byt").decode(),
    "WAD_KSEF_ENVIRONMENT": "TEST",
    "WAD_JPK_GATEWAY_ENVIRONMENT": "TEST",
    "WAD_EDEKLARACJE_ENVIRONMENT": "TEST",
}

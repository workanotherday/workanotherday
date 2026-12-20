"""Sending a PIT-28 through e-Deklaracje, the Ministry of Finance's gateway for returns sent from
software.

The gateway is a SOAP service (GateService 4.0, Specyfikacja We-Wy v2.4) with two operations used
here: `sendUnsignDocument` takes the return, base64-encoded, and answers with a reference, and
`requestUPO` answers for that reference with a status and, once the return is processed, the UPO.
Nothing is encrypted to the Ministry and there is no session: the return goes whole in one call.

What signs it is dane autoryzujące (`wad.authorisation`), appended to the return as its last
element: the taxpayer's NIP, name, date of birth and the revenue from their PIT return for the
year two years before the one it is sent in. The first four are on the seller; the fifth is
typed in when the return is sent and kept nowhere.
"""

# The SOAP 1.1 envelope's namespace, and GateService's, which its requests and answers are in.
SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
NAMESPACE = "https://bramka.e-deklaracje.mf.gov.pl/xsd"

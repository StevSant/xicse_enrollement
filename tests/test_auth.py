import unittest
from unittest.mock import patch

import requests

from enrollment.auth import _make_session, obtener_session


class AuthTests(unittest.TestCase):
    def test_saml_session_has_no_hidden_http_retries(self) -> None:
        session = _make_session()
        try:
            adapter = session.get_adapter("https://aulavirtual.uleam.edu.ec")
            self.assertEqual(adapter.max_retries.total, 0)
        finally:
            session.close()

    @patch("enrollment.auth._get_public_ip", return_value="203.0.113.10")
    @patch("enrollment.auth._saml_intento", return_value=(object(), "html"))
    def test_auth_uses_one_active_flow(
        self, saml_intento: object, get_public_ip: object
    ) -> None:
        result = obtener_session("user", "pass")

        self.assertEqual(result[1], "html")
        self.assertEqual(saml_intento.call_count, 1)  # type: ignore[attr-defined]
        get_public_ip.assert_called_once_with()  # type: ignore[attr-defined]

    @patch("enrollment.auth.time.sleep")
    @patch(
        "enrollment.auth._saml_intento",
        side_effect=[requests.exceptions.ReadTimeout("slow"), (object(), "html")],
    )
    @patch("enrollment.auth._get_public_ip", return_value="203.0.113.10")
    def test_transient_auth_failure_is_retried_sequentially(
        self, get_public_ip: object, saml_intento: object, sleep: object
    ) -> None:
        result = obtener_session("user", "pass")

        self.assertEqual(result[1], "html")
        self.assertEqual(saml_intento.call_count, 2)  # type: ignore[attr-defined]
        self.assertEqual(sleep.call_count, 1)  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()

import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

import requests

import main
from enrollment.registrar import EnrollmentOutcomeUnknown, SessionExpiredError


def course(name: str) -> dict[str, object]:
    return {"descripcion": name, "paralelo": "A"}


class MainEnrollmentTests(unittest.TestCase):
    @patch("main.time.sleep")
    @patch("main.obtener_session")
    @patch(
        "main.fetch_cursos",
        side_effect=[SessionExpiredError("expired"), {"materias": []}],
    )
    def test_session_reauth_waits_before_repeating_course_request(
        self,
        fetch: object,
        obtener_session: object,
        sleep: object,
    ) -> None:
        old_session = MagicMock()
        new_session = MagicMock()
        obtener_session.return_value = (new_session, "html")  # type: ignore[attr-defined]

        session, data = main._cargar_cursos_hasta_disponible(
            old_session,
            1001323,
            5,
            "user",
            "pass",
            main.time.monotonic() + 60,
            5,
            15,
        )

        self.assertIs(session, new_session)
        self.assertEqual(data, {"materias": []})
        self.assertEqual(fetch.call_count, 2)  # type: ignore[attr-defined]
        obtener_session.assert_called_once_with("user", "pass")  # type: ignore[attr-defined]
        old_session.close.assert_called_once_with()
        sleep.assert_called_once_with(5)  # type: ignore[attr-defined]

    @patch("main.time.sleep")
    @patch(
        "main.fetch_cursos",
        side_effect=[requests.exceptions.ReadTimeout("slow"), {"materias": [{"idcurso": 1}]}],
    )
    def test_course_loading_retries_after_a_completed_timeout(
        self, fetch: object, sleep: object
    ) -> None:
        session, data = main._cargar_cursos_hasta_disponible(
            object(),
            1001323,
            5,
            "user",
            "pass",
            main.time.monotonic() + 60,
            5,
            15,
        )

        self.assertIsNotNone(session)
        self.assertEqual(data["materias"], [{"idcurso": 1}])
        self.assertEqual(fetch.call_count, 2)  # type: ignore[attr-defined]
        sleep.assert_called_once_with(5)  # type: ignore[attr-defined]

    def test_parallel_alternatives_are_skipped_when_level_is_registered(self) -> None:
        materias = [
            {"descripcion": "Course B", "nivel": 5, "paralelo": "B", "boton": "Retirarme"},
            {"descripcion": "Course A", "nivel": 5, "paralelo": "A", "boton": "Registrarme"},
        ]

        self.assertEqual(main._filtrar_cursos(materias, "A"), [])

    @patch("main.time.sleep")
    @patch("main.inscribir_curso", side_effect=[True, False])
    def test_enrollment_is_sequential(
        self, inscribir: object, sleep: object
    ) -> None:
        cursos = [course("one"), course("two")]

        result = main._inscribir_paralelo(object(), cursos)

        self.assertEqual(result[0], ["one"])
        self.assertEqual(result[1], ["two"])
        self.assertEqual(result[2], [])
        self.assertEqual(result[3], [])
        self.assertFalse(result[4])
        self.assertEqual(inscribir.call_count, 2)  # type: ignore[attr-defined]
        self.assertEqual(sleep.call_count, 1)  # type: ignore[attr-defined]

    @patch("main.inscribir_curso", side_effect=EnrollmentOutcomeUnknown("unknown"))
    def test_unknown_result_is_not_retried(self, inscribir: object) -> None:
        result = main._inscribir_paralelo(object(), [course("one")])

        self.assertEqual(result[0], [])
        self.assertEqual(result[1], [])
        self.assertEqual(result[2], [])
        self.assertEqual([item["descripcion"] for item in result[3]], ["one"])
        self.assertFalse(result[4])
        self.assertEqual(inscribir.call_count, 1)  # type: ignore[attr-defined]

    @patch("main.inscribir_curso", side_effect=SessionExpiredError("expired"))
    def test_expired_session_stops_new_posts(self, inscribir: object) -> None:
        result = main._inscribir_paralelo(
            object(), [course("one"), course("two")]
        )

        self.assertEqual([item["descripcion"] for item in result[2]], ["two"])
        self.assertEqual([item["descripcion"] for item in result[3]], ["one"])
        self.assertTrue(result[4])
        self.assertEqual(inscribir.call_count, 1)  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()

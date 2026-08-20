import json
import unittest

import requests

from enrollment.registrar import (
    CourseListUnavailableError,
    EnrollmentOutcomeUnknown,
    EnrollmentSkipped,
    fetch_cursos,
    fetch_periodo,
    inscribir_curso,
)


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200):
        self.content = json.dumps(payload).encode()
        self.text = self.content.decode()
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            response = requests.Response()
            response.status_code = self.status_code
            raise requests.HTTPError(response=response)


class FakeSession:
    def __init__(self, response: object = None, error: Exception = None):
        self.response = response
        self.error = error
        self.calls = 0
        self.last_kwargs = {}

    def post(self, *args: object, **kwargs: object) -> FakeResponse:
        self.calls += 1
        self.last_kwargs = kwargs
        if self.error is not None:
            raise self.error
        return self.response  # type: ignore[return-value]


def sample_course() -> dict[str, object]:
    return {
        "idcurso": 1,
        "idhorario": 2,
        "idmateria": 3,
        "idperiododocente": 4,
        "descripcion": "Algorithms",
        "paralelo": "A",
    }


class RegistrarTests(unittest.TestCase):
    def test_fetch_periodo_prefers_latest_ordinary_period(self) -> None:
        html = """
        <select id="idperiodo">
          <option value="100-1">2026-1 PRÁCTICAS</option>
          <option value="200-1">2026-2 PERIODO ORDINARIO</option>
          <option value="150-1">2026-1 PERIODO ORDINARIO</option>
        </select>
        """
        self.assertEqual(fetch_periodo(html), 200)

    def test_successful_enrollment_is_one_post(self) -> None:
        session = FakeSession(FakeResponse({"codMsg": 1, "mensaje": "ok"}))

        self.assertTrue(inscribir_curso(session, sample_course()))
        self.assertEqual(session.calls, 1)

    def test_course_request_matches_portal_pagination_payload(self) -> None:
        session = FakeSession(FakeResponse({"materias": []}))

        result = fetch_cursos(session, 1001323, 5)

        self.assertEqual(result, {"materias": [], "cant_m": 0})
        self.assertEqual(session.calls, 1)
        self.assertEqual(session.last_kwargs["data"]["start"], 0)
        self.assertEqual(session.last_kwargs["data"]["limit"], 200)

    def test_timeout_is_not_replayed(self) -> None:
        session = FakeSession(error=requests.exceptions.ReadTimeout("slow"))

        with self.assertRaises(EnrollmentOutcomeUnknown):
            inscribir_curso(session, sample_course())
        self.assertEqual(session.calls, 1)

    def test_course_timeout_is_not_replayed(self) -> None:
        session = FakeSession(error=requests.exceptions.ReadTimeout("slow"))

        with self.assertRaises(requests.exceptions.ReadTimeout):
            fetch_cursos(session, 1001323, 5)

        self.assertEqual(session.calls, 1)

    def test_non_json_course_response_is_retryable_portal_error(self) -> None:
        session = FakeSession(FakeResponse("<html>servidor ocupado</html>"))

        with self.assertRaises(CourseListUnavailableError):
            fetch_cursos(session, 1001323, 5)

        self.assertEqual(session.calls, 1)

    def test_other_parallel_rejection_is_skipped(self) -> None:
        session = FakeSession(
            FakeResponse(
                {
                    "codMsg": 3,
                    "mensaje": "Usted ya se encuentra registrado en otro paralelo para este nivel.",
                }
            )
        )

        with self.assertRaises(EnrollmentSkipped):
            inscribir_curso(session, sample_course())
        self.assertEqual(session.calls, 1)


if __name__ == "__main__":
    unittest.main()

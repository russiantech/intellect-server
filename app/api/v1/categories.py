"""
Deprecated module — intentionally empty.

Category and tutor-assignment administration is served by ``app/api/v1/admin.py``
under ``/api/v1/admin/categories`` and ``/api/v1/admin/tutor-assignments``; that is
the implementation the frontend calls. This file previously held an unmounted,
duplicated copy of those routes (two ``router`` objects, each defining the same
tutor-assignment endpoints). It was never included in ``v1_router`` so removing
it changes no runtime behaviour.
"""

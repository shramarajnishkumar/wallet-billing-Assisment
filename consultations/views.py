from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from accounts.permissions import IsProviderRole, IsUserRole
from consultations.models import ConsultationSession
from consultations.serializers import (
    ConsultationSessionSerializer,
    SessionAssignSerializer,
    SessionCreateSerializer,
)
from consultations.services import (
    PermissionDeniedError,
    SessionError,
    accept_session,
    assign_session,
    bill_active_session,
    cancel_session,
    create_session,
    end_session,
    start_session,
)


def _participant_sessions_for(user: User):
    return ConsultationSession.objects.filter(Q(user=user) | Q(provider=user))


class SessionListCreateView(generics.ListCreateAPIView):
    """List sessions for the current user/provider or create a new session."""

    serializer_class = ConsultationSessionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return _participant_sessions_for(self.request.user)

    def create(self, request, *args, **kwargs):
        if request.user.role != User.Role.USER:
            return Response(
                {"detail": "Only users with the USER role can create a session."},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = SessionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            session = create_session(
                user=request.user,
                per_minute_cost=serializer.validated_data["per_minute_cost"],
            )
        except SessionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            ConsultationSessionSerializer(session).data,
            status=status.HTTP_201_CREATED,
        )


class SessionDetailView(generics.RetrieveAPIView):
    """Retrieve a single consultation session for its participants."""

    serializer_class = ConsultationSessionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return _participant_sessions_for(self.request.user)


class SessionAssignView(APIView):
    """Assign a provider to an unassigned consultation session."""

    permission_classes = [IsUserRole]

    def post(self, request, pk: int):
        get_object_or_404(_participant_sessions_for(request.user), pk=pk)
        serializer = SessionAssignSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        provider = get_object_or_404(User, pk=serializer.validated_data["provider_id"])
        try:
            session = assign_session(session_id=pk, acting_user=request.user, provider=provider)
        except PermissionDeniedError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except SessionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ConsultationSessionSerializer(session).data, status=status.HTTP_200_OK)


class SessionAcceptView(APIView):
    """Allow the assigned provider to accept a consultation session."""

    permission_classes = [IsProviderRole]

    def post(self, request, pk: int):
        get_object_or_404(_participant_sessions_for(request.user), pk=pk)
        try:
            session = accept_session(session_id=pk, provider=request.user)
        except PermissionDeniedError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except SessionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ConsultationSessionSerializer(session).data, status=status.HTTP_200_OK)


class SessionStartView(APIView):
    """Start an accepted session after checking 5x minimum balance."""

    permission_classes = [IsUserRole]

    def post(self, request, pk: int):
        get_object_or_404(_participant_sessions_for(request.user), pk=pk)
        try:
            session = start_session(session_id=pk, acting_user=request.user)
        except PermissionDeniedError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except SessionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ConsultationSessionSerializer(session).data, status=status.HTTP_200_OK)


class SessionEndView(APIView):
    """End an in-progress session by user or provider."""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk: int):
        get_object_or_404(_participant_sessions_for(request.user), pk=pk)
        ended_by = (
            ConsultationSession.EndedBy.PROVIDER
            if request.user.role == User.Role.PROVIDER
            else ConsultationSession.EndedBy.USER
        )
        try:
            session = end_session(session_id=pk, actor=request.user, ended_by=ended_by)
        except PermissionDeniedError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except SessionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ConsultationSessionSerializer(session).data, status=status.HTTP_200_OK)


class SessionCancelView(APIView):
    """Cancel a session prior to starting."""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk: int):
        get_object_or_404(_participant_sessions_for(request.user), pk=pk)
        try:
            session = cancel_session(session_id=pk, acting_user=request.user)
        except PermissionDeniedError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except SessionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ConsultationSessionSerializer(session).data, status=status.HTTP_200_OK)


class SessionBillView(APIView):
    """Trigger synchronous per-minute billing for an active session."""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk: int):
        get_object_or_404(_participant_sessions_for(request.user), pk=pk)
        try:
            session, newly_billed = bill_active_session(session_id=pk)
        except PermissionDeniedError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
        except SessionError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                "session": ConsultationSessionSerializer(session).data,
                "newly_billed_minutes": newly_billed,
            },
            status=status.HTTP_200_OK,
        )

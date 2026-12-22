"use client";

import { ImageOff, RotateCw } from "lucide-react";

import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { ImageContent } from "@/lib/api/content";
import { useImageSrc } from "@/lib/api/images";
import { cn } from "@/lib/utils";

// A 1px outline that is pure black or white at low opacity, so it never tints the image edge.
export const imageOutline = "outline outline-1 -outline-offset-1 outline-black/10 dark:outline-white/10";

/** Images in a message as small thumbnails; each opens full size in a dialog. */
export function ImageThumbnails({ images, className }: { images: ImageContent[]; className?: string }) {
  if (images.length === 0) return null;
  return (
    <div className={cn("flex flex-wrap gap-2", className)}>
      {images.map((image, index) => (
        <Thumbnail key={image.id ?? index} image={image} number={index + 1} />
      ))}
    </div>
  );
}

// One image: a placeholder of the same size while a stored copy loads, and a box saying why when it can't, so the
// message never shifts as its images arrive.
function Thumbnail({ image, number }: { image: ImageContent; number: number }) {
  const { src, loading, error, retry } = useImageSrc(image);
  if (loading) return <Skeleton className="size-24 rounded-lg" aria-label={`Loading image ${number}`} />;
  if (!src) {
    const reason = error?.message ?? "This image couldn't load.";
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          {retry ? (
            <button
              type="button"
              onClick={retry}
              aria-label={`Image ${number} didn't load: ${reason} Try again`}
              className="flex size-24 flex-col items-center justify-center gap-1.5 rounded-lg border border-dashed border-input text-xs text-muted-foreground transition-colors hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            >
              <RotateCw className="size-4" strokeWidth={1.75} aria-hidden />
              Retry
            </button>
          ) : (
            <span
              tabIndex={0}
              role="img"
              aria-label={`Image ${number}: ${reason}`}
              className="flex size-24 flex-col items-center justify-center gap-1.5 rounded-lg border border-dashed border-input text-xs text-muted-foreground"
            >
              <ImageOff className="size-4" strokeWidth={1.75} aria-hidden />
              Not available
            </span>
          )}
        </TooltipTrigger>
        <TooltipContent>{retry ? `${reason} Press to try again.` : reason}</TooltipContent>
      </Tooltip>
    );
  }
  return (
    <Dialog>
      <DialogTrigger className="rounded-lg focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none">
        {/* eslint-disable-next-line @next/next/no-img-element -- object and data: URLs; next/image can't optimize them. */}
        <img src={src} alt={`Attached image ${number}`} className={cn("size-24 rounded-lg object-cover", imageOutline)} />
      </DialogTrigger>
      <DialogContent className="w-auto p-2 sm:max-w-[min(90vw,64rem)]">
        <DialogTitle className="sr-only">Image {number}</DialogTitle>
        {/* eslint-disable-next-line @next/next/no-img-element -- see above. */}
        <img
          src={src}
          alt={`Attached image ${number}, full size`}
          className={cn("max-h-[85vh] w-auto rounded-sm object-contain", imageOutline)}
        />
      </DialogContent>
    </Dialog>
  );
}
